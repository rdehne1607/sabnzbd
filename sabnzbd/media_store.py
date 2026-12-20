"""Explicit boto3 operations for application media paths."""
import builtins
import io
import json
import secrets
import re
import os
import stat as modes
import tempfile
import threading
import weakref
from contextlib import closing

from . import media_native

_root = media_native.storage_root
_s3 = media_native.client
_bucket = media_native.active.get("Bucket")
_prefix = media_native.active.get("Prefix", "") + "/"
_writers = weakref.WeakSet()
_block = 16 << 20


_libraries = {}
if os.getenv("MEDIA_LIBRARIES"):
    with builtins.open(os.environ["MEDIA_LIBRARIES"]) as config:
        for tag, settings in json.load(config).items():
            if not re.fullmatch("[a-z][a-z0-9-]*", tag) or settings["Prefix"] != "refs" or settings["Mode"] != media_native.active["Mode"]:
                raise ValueError("Invalid library configuration")
            api = media_native._client(settings)
            media_native._test(api, settings)
            _libraries[tag] = (api, settings["Bucket"])
    if not _libraries or _prefix != "refs/":
        raise ValueError("Invalid library settings")


def _tag(key):
    return key.split("/")[1]


def _store(key):
    if not _libraries:
        return _s3, _bucket
    if _tag(key) not in _libraries:
        raise ValueError("Unknown library category")
    return _libraries[_tag(key)]


def _resolve(key):
    if not _libraries:
        return key, None
    api, bucket = _store(key)
    try:
        ref = api.get_object(Bucket=bucket, Key=key, Range="bytes=0-64")
    except api.exceptions.ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            return None, None
        raise
    with closing(ref["Body"]) as body:
        identity = body.read(65).decode("ascii")
    if not re.fullmatch("[0-9a-f]{64}", identity):
        raise ValueError("Malformed object reference")
    return f"objects/{_tag(key)}/{identity}", ref["ETag"]


def _link(key, payload, expected):
    if _tag(key) != _tag(payload):
        raise ValueError("Cross-library rename")
    api, bucket = _store(key)
    guard = {"IfMatch": expected} if expected else {"IfNoneMatch": "*"}
    return api.put_object(Bucket=bucket, Key=key, Body=payload.split("/")[2].encode("ascii"), **guard)["ETag"]


def flush():
    for stream in list(_writers):
        stream.flush()


def owns(path):
    return bool(_root and isinstance(path, (str, os.PathLike)) and
                (str(path) == _root or str(path).startswith(_root + "/")))


def _key(path):
    if not owns(path):
        raise ValueError("Not an object path")
    name = str(path)[len(_root):].strip("/")
    if name and any(p in ("", ".", "..", ".media-pending") or "\\" in p or "\0" in p for p in name.split("/")):
        raise ValueError("Invalid object key")
    return _prefix + name


def _writable():
    if media_native.active.get("Mode") != "primary":
        raise PermissionError("Read-only S3 prefix")


def _head(key):
    _s3, _bucket = _store(key)
    try:
        return _s3.head_object(Bucket=_bucket, Key=key)
    except _s3.exceptions.ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise


def stat(path, **kwargs):
    if not owns(path):
        return os.stat(path, **kwargs)
    key = _key(path)
    virtual = key == _prefix or (_libraries and key[len(_prefix):] in _libraries)
    if not virtual:
        _s3, _bucket = _store(key)
    payload = None if virtual else _resolve(key)[0]
    item = _head(payload) if payload else None
    if payload and _libraries and not item:
        raise OSError("Dangling library reference")
    if item:
        mode, size, modified = modes.S_IFREG | 0o600, item["ContentLength"], item["LastModified"].timestamp()
    else:
        if not virtual and not _s3.list_objects_v2(Bucket=_bucket, Prefix=key + "/", MaxKeys=1).get("Contents"):
            raise FileNotFoundError(path)
        mode, size, modified = modes.S_IFDIR | 0o700, 0, 0
    if media_native.active["Mode"] == "primary-ro":
        mode &= ~0o200
    return os.stat_result((mode, 0, 0, 1, os.getuid(), os.getgid(), size, modified, modified, modified))


def exists(path):
    if not owns(path):
        return os.path.exists(path)
    try:
        stat(path)
        return True
    except FileNotFoundError:
        return False


def isdir(path):
    return os.path.isdir(path) if not owns(path) else exists(path) and modes.S_ISDIR(stat(path).st_mode)


def isfile(path):
    return os.path.isfile(path) if not owns(path) else exists(path) and modes.S_ISREG(stat(path).st_mode)


def getsize(path):
    return stat(path).st_size


def makedirs(path, mode=0o777, exist_ok=False):
    if not owns(path):
        return os.makedirs(path, mode, exist_ok)
    if exists(path):
        if exist_ok and isdir(path):
            return
        raise FileExistsError(path)
    _writable()
    _s3, _bucket = _store(_key(path))
    _s3.put_object(Bucket=_bucket, Key=_key(path) + "/", Body=b"")


def remove(path):
    if owns(path):
        _writable()
        _s3, _bucket = _store(_key(path))
        _s3.delete_object(Bucket=_bucket, Key=_key(path))
    else:
        os.remove(path)


def chmod(path, mode):
    if not owns(path):
        os.chmod(path, mode)


def rename(source, target):
    if not owns(source) and not owns(target):
        return os.rename(source, target)
    _writable()
    if os.fspath(source) == os.fspath(target):
        return
    if owns(source) and owns(target):
        if _libraries:
            payload, expected = _resolve(_key(source))
            if not payload or not _head(payload):
                raise FileNotFoundError(source)
            _link(_key(target), payload, _resolve(_key(target))[1])
            if _resolve(_key(source))[1] != expected:
                raise OSError("Source changed during rename")
        else:
            _s3.copy({"Bucket": _bucket, "Key": _key(source)}, _bucket, _key(target))
    else:
        import shutil
        with open(source, "rb") as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
    if getsize(target) != getsize(source):
        raise OSError("Object size mismatch")
    remove(source)


class Entry:
    def __init__(self, folder, name, directory):
        self.name = name
        self.path = os.path.join(folder, name)
        self.directory = directory

    def is_file(self, **kwargs):
        return not self.directory

    def is_dir(self, **kwargs):
        return self.directory

    def stat(self, **kwargs):
        return stat(self.path)


def _entries(path):
    prefix = _key(path).rstrip("/") + "/"
    if _libraries and prefix == _prefix:
        for name in _libraries:
            yield Entry(path, name, True)
        return
    _s3, _bucket = _store(prefix)
    for page in _s3.get_paginator("list_objects_v2").paginate(Bucket=_bucket, Prefix=prefix, Delimiter="/"):
        for field, key in (("CommonPrefixes", "Prefix"), ("Contents", "Key")):
            for item in page.get(field, []):
                name = item[key][len(prefix):].rstrip("/")
                if name not in ("", ".", "..", ".media-pending"):
                    yield Entry(path, name, key == "Prefix")


def scandir(path):
    return _entries(path) if owns(path) else os.scandir(path)


def listdir(path):
    return [entry.name for entry in scandir(path)]


class ObjectFile(io.RawIOBase):
    def __init__(self, path, mode):
        self.name, self.mode = str(path), mode
        self.reference = _key(path)
        self.api, self.bucket = _store(self.reference)
        self.key, self.revision = _resolve(self.reference)
        self.lock = threading.RLock()
        self.modified = False
        self.pending = {}
        self.buffer = None
        self.start = -1
        self.dirty = False
        if self.writable():
            _writable()
        meta = _head(self.key) if self.key else None
        if not meta and mode[0] == "r":
            raise FileNotFoundError(path)
        if meta and mode[0] == "x":
            raise FileExistsError(path)
        self.etag = meta and meta["ETag"]
        self.modified = not meta or mode[0] == "w"
        self.length = self.original = 0 if self.modified else meta["ContentLength"]
        self.position = self.length if mode[0] == "a" else 0
        if self.writable():
            _writers.add(self)

    def readable(self):
        return self.mode[0] == "r" or "+" in self.mode

    def writable(self):
        return self.mode[0] != "r" or "+" in self.mode

    def seekable(self):
        return True

    def seek(self, offset, whence=0):
        if whence not in (0, 1, 2):
            raise ValueError("Invalid whence")
        position = (0, self.position, self.length)[whence] + offset
        if position < 0:
            raise ValueError("Negative position")
        self.position = position
        return position

    def _spill(self):
        if not self.dirty:
            return
        import secrets
        key = (f"pending/{_tag(self.reference)}/" if _libraries else _prefix + ".media-pending/") + secrets.token_hex(24)
        size = min(_block, self.length - self.start)
        self.api.put_object(Bucket=self.bucket, Key=key, Body=bytes(self.buffer[:size]))
        if self.start in self.pending:
            self.api.delete_object(Bucket=self.bucket, Key=self.pending[self.start][0])
        self.pending[self.start] = key, size
        self.dirty = False

    def _load(self):
        width = _block if self.writable() else 1 << 20
        start = self.position // width * width
        if start != self.start:
            self._spill()
            key, end = self.pending.get(start, (self.key, self.original))
            offset = start if key == self.key else 0
            size = min(width, end - offset)
            buffer = bytearray(width)
            if size > 0:
                guard = {"IfMatch": self.etag} if key == self.key else {}
                data = self.api.get_object(Bucket=self.bucket, Key=key, Range=f"bytes={offset}-{offset+size-1}", **guard)
                with closing(data["Body"]) as body:
                    part = body.read()
                if len(part) != size:
                    raise IOError("Incomplete S3 range")
                buffer[:size] = part
            self.buffer, self.start = buffer, start
        return self.position - start

    def readinto(self, buffer):
        if self.position >= self.length:
            return 0
        index = self._load()
        size = min(len(buffer), len(self.buffer) - index, self.length - self.position)
        buffer[:size] = self.buffer[index:index + size]
        self.position += size
        return size

    def write(self, data):
        with self.lock:
            if not self.writable() or self.closed:
                raise io.UnsupportedOperation("write")
            if self.mode[0] == "a":
                self.position = self.length
            index = self._load()
            size = min(len(data), _block - index)
            self.buffer[index:index + size] = data[:size]
            self.position += size
            self.length = max(self.position, self.length)
            self.dirty = self.modified = True
            return size

    def truncate(self, size=None):
        _writable()
        if not self.writable():
            raise io.UnsupportedOperation("truncate")
        size = self.position if size is None else size
        if size < 0:
            raise ValueError("Negative size")
        self._spill()
        self.start = -1
        for start, (key, length) in list(self.pending.items()):
            if start >= size:
                self.api.delete_object(Bucket=self.bucket, Key=key)
                del self.pending[start]
            else:
                self.pending[start] = key, min(length, size - start)
        self.original = min(self.original, size)
        self.length, self.modified = size, True
        return size

    def _multipart(self, guard, output):
        self._spill()
        stride = ((self.length - 1) // (_block * 10000) + 1) * _block
        if stride > 5 << 30:
            raise OSError("Object exceeds multipart capacity")
        upload = self.api.create_multipart_upload(Bucket=self.bucket, Key=output)
        args = dict(Bucket=self.bucket, Key=output, UploadId=upload["UploadId"])
        parts = []
        try:
            for number, pos in enumerate(range(0, self.length, stride), 1):
                size = min(stride, self.length - pos)
                key, length = self.pending.get(pos, (self.key, self.original - pos))
                if stride == _block and length >= size:
                    start = pos if key == self.key else 0
                    condition = {"CopySourceIfMatch": self.etag} if key == self.key else {}
                    copied = self.api.upload_part_copy(**args, PartNumber=number, CopySource={"Bucket": self.bucket, "Key": key},
                                                  CopySourceRange=f"bytes={start}-{start+size-1}", **condition)
                    etag = copied["CopyPartResult"]["ETag"]
                else:
                    with tempfile.TemporaryFile() as body:
                        self.position = pos
                        while self.position < pos + size:
                            offset = self._load()
                            n = min(_block - offset, pos + size - self.position)
                            body.write(self.buffer[offset:offset+n])
                            self.position += n
                        body.seek(0)
                        etag = self.api.upload_part(**args, PartNumber=number, Body=body)["ETag"]
                parts.append(dict(PartNumber=number, ETag=etag))
            return self.api.complete_multipart_upload(**args, MultipartUpload={"Parts": parts}, **guard)
        except Exception:
            self.api.abort_multipart_upload(**args)
            raise

    def flush(self):
        if not getattr(self, "modified", False):
            return
        with self.lock:
            saved = self.position
            output = f"objects/{_tag(self.reference)}/{secrets.token_hex(32)}" if _libraries else self.key
            guard = {"IfMatch": self.etag} if self.etag and not _libraries else {"IfNoneMatch": "*"}
            try:
                if self.length > _block:
                    response = self._multipart(guard, output)
                else:
                    self.position = 0
                    self._load()
                    response = self.api.put_object(Bucket=self.bucket, Key=output, Body=bytes(self.buffer[:self.length]), **guard)
                if _libraries:
                    self.revision = _link(self.reference, output, self.revision)
                self.key = output
                self.etag = response["ETag"]
                self.original = self.length
                self.dirty = self.modified = False
                for key, _ in self.pending.values():
                    self.api.delete_object(Bucket=self.bucket, Key=key)
                self.pending.clear()
            finally:
                self.position = saved


def open(path, mode="r", buffering=-1, encoding=None, errors=None, newline=None, **kwargs):
    if not owns(path):
        return builtins.open(path, mode, buffering, encoding, errors, newline, **kwargs)
    raw = ObjectFile(path, mode)
    if buffering == 0:
        return raw
    cls = io.BufferedRandom if "+" in mode else io.BufferedReader if raw.readable() else io.BufferedWriter
    stream = cls(raw, buffering if buffering > 1 else 262144)
    if "b" in mode:
        return stream
    return io.TextIOWrapper(stream, encoding=encoding, errors=errors, newline=newline)


def enabled():
    return bool(_root)


def publish(cache, folder, paths, category):
    """Publish verified outputs before removing any local temporary files."""
    import shutil
    from pathlib import Path
    base = Path(cache).resolve(strict=True)
    job = Path(folder).resolve(strict=True)
    if _libraries and category not in _libraries:
        raise ValueError("Unknown SABnzbd category")
    root = Path(_root) / category / "downloads/sabnzbd" if _libraries else Path(_root)
    destination = root / job.relative_to(base)
    outputs = set()
    for item in paths:
        path = Path(item)
        if not path.exists():
            continue
        if path.is_symlink():
            raise ValueError("Refusing symlink in completed job")
        for child in path.rglob("*") if path.is_dir() else [path]:
            if child.is_symlink():
                raise ValueError("Refusing symlink in completed job")
            if child.is_file():
                child.resolve().relative_to(job)
                outputs.add(child.resolve())
    if not outputs:
        raise OSError("No completed files to publish")
    for source in sorted(outputs):
        target = root / source.relative_to(base)
        makedirs(target.parent, exist_ok=True)
        with source.open("rb") as src, open(target, "xb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        if getsize(target) != source.stat().st_size:
            raise OSError("S3 verification failed")
    for source in outputs:
        source.unlink()
        parent = source.parent
        while parent != base and parent.is_relative_to(job):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    return str(destination)
