"""Private application settings and native boto3 client."""
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

APP = "sabnzbd"
FIELDS = "Mode Bucket Prefix Region Endpoint Access Secret Session PathStyle ISSUER RESOURCE TOKEN_URL INTROSPECTION_URL CLIENT_ID CLIENT_SECRET SCOPE ALLOWED_CLIENTS TARGETS LOGIN_ID LOGIN_SECRET SUBJECT USER_ID AUTHORIZE_URL USERINFO_URL".split()
SECRETS = {"Secret": ("Endpoint", "Region", "Access"), "Session": ("Endpoint", "Region", "Access"),
           "CLIENT_SECRET": ("TOKEN_URL", "ISSUER", "CLIENT_ID"),
           "LOGIN_SECRET": ("ISSUER", "TOKEN_URL", "LOGIN_ID")}
parent = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "media-native"
directory = Path(os.environ.get("MEDIA_SETTINGS_DIR", parent)) / APP
if not directory.is_absolute() or directory.is_symlink():
    raise RuntimeError("Invalid service settings directory")
directory.mkdir(mode=0o700, parents=True, exist_ok=True)
directory.chmod(0o700)
if os.name == "posix":
    import fcntl
    _instance = (directory / "instance.lock").open("a")
    fcntl.flock(_instance, fcntl.LOCK_EX | fcntl.LOCK_NB)
_lock = threading.Lock()


def _save(path, text):
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def _root(config):
    if not config.get("Mode"):
        return None
    if os.getenv("MEDIA_LIBRARIES"):
        return "/libraries"
    identity = "\n".join(config.get(k, "") for k in ("Endpoint", "Bucket", "Prefix"))
    return str(directory / ("store-" + hashlib.sha256(identity.encode()).hexdigest()[:24]) / "objects")


class Invalid(Exception):
    pass


def _url(value, endpoint=False):
    u = urlsplit(value)
    return (u.hostname and not u.username and not u.password and not u.query and not u.fragment
            and (not endpoint or u.path in ("", "/"))
            and (u.scheme == "https" or (endpoint and u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"))))


def _validate(f):
    required = []
    if f.get("Mode"):
        if f["Mode"] not in ("primary", "primary-ro"):
            raise Invalid("Choose a primary storage mode.")
        if (not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", f.get("Bucket", ""))
                or not re.fullmatch(r"[a-z0-9-]+", f.get("Region", ""))
                or any(not p or p.startswith(".") or "\\" in p for p in f.get("Prefix", "").split("/"))
                or (f.get("Endpoint") and not _url(f["Endpoint"], True))):
            raise Invalid("Check bucket, region, prefix and HTTPS endpoint.")
        required.extend(("Access", "Secret"))
    for k in ("ISSUER", "TOKEN_URL", "RESOURCE", "INTROSPECTION_URL", "AUTHORIZE_URL", "USERINFO_URL"):
        if f.get(k) and not _url(f[k]):
            raise Invalid("Use an HTTPS URL for " + k)
    if f.get("LOGIN_ID"):
        required.extend(("ISSUER", "RESOURCE", "SUBJECT", "LOGIN_SECRET", "TOKEN_URL", "AUTHORIZE_URL", "USERINFO_URL"))
    if f.get("ALLOWED_CLIENTS"):
        required.extend(("CLIENT_ID", "CLIENT_SECRET", "TOKEN_URL", "ISSUER", "RESOURCE", "SCOPE", "INTROSPECTION_URL"))
    if f.get("TARGETS"):
        required.extend(("CLIENT_ID", "CLIENT_SECRET", "TOKEN_URL"))
        targets = json.loads(f["TARGETS"])
        if not isinstance(targets, dict) or any(not _url(k) or not v for k, v in targets.items()):
            raise Invalid("Invalid OAuth targets.")
    for k in required:
        if not f.get(k):
            raise Invalid("Missing " + k)


def _client(f):
    import boto3
    from botocore.config import Config
    return boto3.client("s3", aws_access_key_id=f["Access"], aws_secret_access_key=f["Secret"],
                        aws_session_token=f.get("Session") or None, endpoint_url=f.get("Endpoint") or None,
                        region_name=f["Region"], config=Config(signature_version="s3v4",
                        s3={"addressing_style": "path" if f.get("PathStyle") == "yes" else "auto"}))


def _test(s3, f):
    s3.list_objects_v2(Bucket=f["Bucket"], Prefix=f["Prefix"] + "/", MaxKeys=1)


_key_file = directory / "admin.key"
if not _key_file.exists():
    _save(_key_file, secrets.token_hex(32) + "\n")
_admin = _key_file.read_text().strip()
if len(_admin) != 64:
    raise RuntimeError("Invalid administrator key")
_path = directory / "settings.json"
_current = json.loads(_path.read_text()) if _path.exists() else {}
_validate(_current)
active = dict(_current)
storage_root = _root(active)
if storage_root and os.path.lexists(storage_root):
    raise RuntimeError("S3 path already exists locally")
client = _client(active) if storage_root else None
if os.environ.get("MEDIA_PRIMARY_REQUIRED") == "1":
    if not client:
        raise RuntimeError("Primary S3 storage is required")
    _test(client, active)
for field in FIELDS:
    if field.isupper() and active.get(field):
        os.environ["MEDIA_OAUTH_" + field] = active[field]


def _api(payload):
    global _current
    if len(payload) > 65536:
        raise Invalid("Request too large.")
    request = json.loads(payload)
    if not secrets.compare_digest(request.get("key", ""), _admin):
        raise Invalid("Invalid administrator key.")
    action = request["action"]
    status = "Ready"
    if action in ("save", "test"):
        if request.get("revision", "") != _current.get("revision", ""):
            raise Invalid("Reload settings before saving.")
        raw = request["config"]
        new = {k: raw.get(k, "").strip() for k in FIELDS}
        for secret, destinations in SECRETS.items():
            if not new[secret] and raw.get("clear" + secret) != "yes":
                if _current.get(secret) and any(new[k] != _current.get(k, "") for k in destinations):
                    raise Invalid("Re-enter or clear " + secret + " before changing its destination.")
                new[secret] = _current.get(secret, "")
        _validate(new)
        if action == "save":
            new["revision"] = secrets.token_hex(16)
            _save(_path, json.dumps(new))
            _current = new
            status = "Saved. Restart to apply settings."
        else:
            with _client(new) as trial:
                _test(trial, new)
            status = "Bucket listing succeeded."
    elif action == "flush":
        from . import media_store
        media_store.flush()
        status = "Pending writes flushed."
    elif action not in ("load", "status"):
        raise Invalid("Unknown action.")
    result = dict(app=APP, status=status, path=_root(_current), direct=bool(client),
                  restart=active != _current, revision=_current.get("revision", ""))
    if action in ("load", "save"):
        result["config"] = {k: "saved" if k in SECRETS and _current.get(k) else _current.get(k, "") for k in FIELDS}
    return result


def render(method, script, payload):
    if method != "POST":
        name = "settings.js" if script else "settings.html"
        return (Path(__file__).parent / "media_settings" / name).read_bytes(), "application/javascript" if script else "text/html"
    with _lock:
        try:
            result = _api(payload)
        except Invalid as exc:
            result = {"error": str(exc)}
        except Exception:
            result = {"error": "Check settings and bucket connectivity."}
        return json.dumps(result).encode(), "application/json"
