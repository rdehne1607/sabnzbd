"""Optional OAuth client credentials and resource-server validation."""
import os
import threading
import time
from urllib.parse import quote_plus, urlsplit

import requests

_cache = {}
_lock = threading.Lock()


def required(key):
    value = os.environ["MEDIA_OAUTH_" + key]
    if not value.strip():
        raise ValueError("Empty OAuth setting")
    return value


def endpoint(key):
    value = required(key)
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.fragment:
        raise ValueError("OAuth requires HTTPS")
    return value


def exchange(data, prefix="CLIENT"):
    auth = (quote_plus(required(prefix + "_ID")), quote_plus(required(prefix + "_SECRET")))
    response = requests.post(endpoint("TOKEN_URL"), data=data, auth=auth, timeout=10, allow_redirects=False)
    response.raise_for_status()
    result = response.json()
    if response.status_code != 200 or result["token_type"].lower() != "bearer" or not result["access_token"]:
        raise ValueError("Invalid token response")
    return result


def machine_token(scope, resource=""):
    with _lock:
        now = time.monotonic()
        token, until = _cache.get((scope, resource), (None, 0))
        if now < until:
            return token
        form = {"grant_type": "client_credentials", "scope": scope}
        if resource:
            form["resource"] = resource
        data = exchange(form)
        token = data["access_token"]
        _cache[scope, resource] = token, now + min(3600, int(data.get("expires_in", 0))) - 30
        return token


def authorized(header):
    scheme, _, token = (header or "").partition(" ")
    if scheme.lower() != "bearer" or not token or not os.getenv("MEDIA_OAUTH_ALLOWED_CLIENTS"):
        return False
    try:
        response = requests.post(
            endpoint("INTROSPECTION_URL"), headers={"Authorization": "Bearer " + machine_token("introspection")},
            data={"token": token, "token_type_hint": "access_token"}, timeout=10, allow_redirects=False,
        )
        response.raise_for_status()
        data = response.json()
        aud = data["aud"]
        now = time.time()
        return (
            response.status_code == 200 and data["active"] is True and data["iss"] == required("ISSUER")
            and bool(data["client_id"]) and data["client_id"] in required("ALLOWED_CLIENTS").split(",")
            and data.get("grant_type", "client_credentials") == "client_credentials"
            and data.get("token_type", "Bearer").lower() == "bearer"
            and data.get("nbf", 0) <= now < data["exp"]
            and required("RESOURCE") in (aud if isinstance(aud, list) else [aud])
            and required("SCOPE") in data["scope"].split()
        )
    except (requests.RequestException, KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return False


# Authorization code + PKCE. User identity comes from the provider's HTTPS
# UserInfo endpoint using the freshly exchanged access token.
def login_url(state, verifier):
    import base64
    import hashlib
    from urllib.parse import urlencode

    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return endpoint("AUTHORIZE_URL") + "?" + urlencode({
        "client_id": required("LOGIN_ID"), "response_type": "code", "scope": "openid",
        "redirect_uri": endpoint("RESOURCE") + "/oauth/callback", "state": state,
        "code_challenge_method": "S256", "code_challenge": challenge,
    })


def login_allowed(code, verifier):
    try:
        token = exchange({"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                          "redirect_uri": endpoint("RESOURCE") + "/oauth/callback"}, "LOGIN")
        result = requests.get(endpoint("USERINFO_URL"), timeout=10, allow_redirects=False,
                              headers={"Authorization": "Bearer " + token["access_token"]})
        return result.status_code == 200 and result.json()["sub"] == required("SUBJECT")
    except (requests.RequestException, KeyError, ValueError, TypeError, AttributeError):
        return False
