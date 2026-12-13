"""A dataset in the GDI starter kit's archive, streamed decrypted into a run's workspace.

The archive's download service checks the member's visas itself, from LS Login,
so every call carries the member's access token. The token comes from the node's
vault for one run and is never written to disk, the environment or an error.

This is not a source in datasource.get_sources: the open /runs API must never
take bearer tokens. Only the node's request path calls it.
"""

import hashlib
import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from datasource import DataSourceError

TIMEOUT = 30


class ArchiveUnavailable(DataSourceError):
    """The archive could not be reached, failed on its side (5xx), or stopped sending
    mid-file (a reset, a body cut short). Try again later.

    Any other failure is the archive's answer about this dataset or member.
    """


@dataclass(frozen=True)
class SdaFile:
    file_id: str
    name: str
    size: int
    sha256: str


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the member's token somewhere else."""

    def redirect_request(self, *args, **kwargs):
        return None


def _open(url, token):
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    return urllib.request.build_opener(_NoRedirect()).open(request, timeout=TIMEOUT)


class _Checked:
    """A body that hashes as it passes and refuses to run past the declared size."""

    def __init__(self, response, size):
        self._response, self._size = response, size
        self.seen, self.digest = 0, hashlib.sha256()

    def read(self, amount=-1):
        try:
            chunk = self._response.read(amount)
        except (OSError, http.client.IncompleteRead) as failure:
            # The connection broke, not the file: the request waits for the next tick.
            raise ArchiveUnavailable(f"the archive stopped mid-file: "
                                     f"{type(failure).__name__}") from None
        self.seen += len(chunk)
        if self.seen > self._size:
            raise DataSourceError("the archive sent more bytes than the file's size")
        self.digest.update(chunk)
        return chunk


class SdaSource:
    """One archive download service (sda-download)."""

    def __init__(self, url, *, insecure_http=False, open_url=None):
        if not url:
            raise ValueError("BIOCHEF_SDA_URL is required for sda bindings")
        if not url.startswith("https://") and not (insecure_http and url.startswith("http://")):
            raise ValueError(f"BIOCHEF_SDA_URL must be https unless "
                             f"BIOCHEF_SDA_INSECURE_HTTP=true: {url}")
        self.url = url.rstrip("/")
        self._open = open_url or _open

    @classmethod
    def from_settings(cls):
        return cls((os.getenv("BIOCHEF_SDA_URL") or "").strip(),
                   insecure_http=os.getenv("BIOCHEF_SDA_INSECURE_HTTP") == "true")

    def _get(self, path, token):
        try:
            return self._open(self.url + path, token)
        except urllib.error.HTTPError as error:
            kind = ArchiveUnavailable if error.code >= 500 else DataSourceError
            raise kind(f"the archive answered {error.code} for "
                       f"{path.split('?')[0]}") from None
        except OSError as error:
            raise ArchiveUnavailable(f"the archive could not be reached: "
                                     f"{type(error).__name__}") from None

    def files(self, dataset_id, token):
        """The dataset's files, with the size and SHA-256 of each once decrypted."""
        path = f"/metadata/datasets/{urllib.parse.quote(dataset_id, safe='')}/files"
        with self._get(path, token) as response:
            try:
                listed = json.loads(response.read())
            except ValueError:
                raise DataSourceError("the archive's file list is not JSON") from None
        if not isinstance(listed, list):
            raise DataSourceError("the archive's file list is not a list")
        return [self._file(entry) for entry in listed]

    @staticmethod
    def _file(entry):
        try:
            name = os.path.basename(entry.get("displayFileName") or entry["filePath"])
            name = name.removesuffix(".c4gh")
            kind = str(entry.get("decryptedFileChecksumType", "sha256")).lower()
            found = SdaFile(str(entry["fileId"]), name, int(entry["decryptedFileSize"]),
                            str(entry["decryptedFileChecksum"]).lower())
        except (AttributeError, KeyError, TypeError, ValueError):
            raise DataSourceError("the archive lists a file without its id, name, "
                                  "size or checksum") from None
        if kind != "sha256" or not name or name.startswith("."):
            raise DataSourceError(f"the archive's file {found.file_id} cannot be "
                                  f"named or checked")
        return found

    def fetch(self, ws, name, file, token):
        """Write one file into the workspace under `name`, checked before it gets that name."""
        staged = f"{name}.part"
        with self._get(f"/files/{urllib.parse.quote(file.file_id, safe='')}", token) as body:
            checked = _Checked(body, file.size)
            try:
                ws.write_stream(staged, checked)
                if checked.seen < file.size:
                    raise ArchiveUnavailable(f"the archive sent {name!r} short: "
                                             f"{checked.seen} of {file.size} bytes")
                if checked.digest.hexdigest() != file.sha256:
                    raise DataSourceError(f"{name!r} is not the file the archive lists: "
                                          f"its SHA-256 differs")
            except BaseException:
                try:
                    os.unlink(os.path.join(ws.path, staged))
                except OSError:
                    pass
                raise
        os.replace(os.path.join(ws.path, staged), os.path.join(ws.path, name))

    def stage(self, ws, dataset_id, token):
        """Every file of the dataset, each under its own name. Returns the names."""
        files = self.files(dataset_id, token)
        names = [file.name for file in files]
        if len(set(names)) != len(names):
            raise DataSourceError(f"{dataset_id} has two files with the same name")
        for file in files:
            self.fetch(ws, file.name, file, token)
        return names
