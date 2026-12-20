"""Load only in the top-level Bazarr or SABnzbd process."""
import os
import sys

if os.getpid() == 1 and os.getenv("SCIM_APP") in {"bazarr","sabnzbd"}:
    try:
        import ctypes
        _directory = ctypes.CDLL("/opt/scim/directory.so")
        if _directory.StartDirectory() != 0:
            raise RuntimeError("directory unavailable")
        os.environ.pop("SCIM_TOKEN", None)
    except Exception:
        print("SCIM startup failed", file=sys.stderr)
        os._exit(78)
