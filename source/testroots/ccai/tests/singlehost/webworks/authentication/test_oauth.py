"""
    Unit tests for :mod:`ccai.webworks.authentication.oauth`.

    Covered:
        - Constructor validation rejects empty provider name and
          missing ``client_id`` / ``client_secret``.
        - ``_resolve_authorize_url`` / ``_resolve_token_url`` /
          ``_resolve_userinfo_url`` walk the documented fallback
          chains and surface a descriptive ``ValueError`` when the
          chain bottoms out.
        - ``_resolve_scope`` honours an explicit override, falls
          back to ``client_kwargs["scope"]``, and returns ``""`` when
          neither source provides one.
        - ``build_authorization_url`` returns a URL whose query
          parameters carry the supplied state, nonce, and provider
          extras (``access_type=offline`` etc.).
        - ``parse_id_token`` rejects a payload with no ``id_token``
          and a payload whose discovery document is missing
          ``jwks_uri``.
        - ``fetch_userinfo`` rejects a payload with no
          ``access_token``.
        - ``generate_oauth_state`` / ``generate_oauth_nonce`` return
          URL-safe random tokens of the documented length.
"""

from ccai.testbase.mocking import create_module_patch

import base64
import json

from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse


from ccai.webworks.authentication.oauth import (
    OAuthClient,
    generate_oauth_nonce,
    generate_oauth_state,
)

from ccai import testbase


# =============================================================================
# Helpers
# =============================================================================


def _b64url(data: bytes) -> str:
    """
        base64url-encode bytes with padding stripped (compact JWS
        rule).
    """
    rtnval = base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")
    return rtnval


def _int_to_b64url(value: int) -> str:
    """
        Encode a big-endian unsigned integer as base64url, the JWK
        encoding for RSA modulus / exponent.
    """
    byte_length = (value.bit_length() + 7) // 8
    raw = value.to_bytes(byte_length, byteorder="big")
    rtnval = _b64url(raw)
    return rtnval


def _make_rs256_id_token(
    claims: Dict[str, Any],
    kid: str,
) -> Tuple[str, Dict[str, List[Dict[str, Any]]]]:
    """
        Sign an RS256 JWT with a freshly generated RSA key using
        :mod:`cryptography`, and return the compact token alongside the
        public-half JWKS a provider would advertise.

        This replaces the previous ``joserfc``-based token minting now
        that webworks owns its JOSE surface in-house; the test signs
        the token with the standard primitive library so the in-house
        verifier is exercised against an independently produced token.

        :param claims: The JWT claim set.
        :param kid: The key id to stamp on the JWK and the JOSE header.

        :returns: A tuple of (compact id_token, jwks document).
    """
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    header = {"alg": "RS256", "typ": "JWT", "kid": kid}

    header_segment = _b64url(json.dumps(header).encode("utf-8"))
    payload_segment = _b64url(json.dumps(claims).encode("utf-8"))
    signing_input = "{}.{}".format(header_segment, payload_segment).encode("ascii")

    signature = private_key.sign(
        signing_input,
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    signature_segment = _b64url(signature)

    id_token = "{}.{}.{}".format(header_segment, payload_segment, signature_segment)

    public_numbers = private_key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": kid,
        "alg": "RS256",
        "use": "sig",
        "n": _int_to_b64url(public_numbers.n),
        "e": _int_to_b64url(public_numbers.e),
    }
    jwks = {"keys": [jwk]}

    return id_token, jwks


def _make_client(
    provider_name: str = "google",
    config_overrides: Optional[Dict[str, Any]] = None,
) -> OAuthClient:
    """
        Construct a baseline :class:`OAuthClient` with the supplied
        provider name and config overrides merged onto the
        canonical Google-shaped config.
    """
    base_config: Dict[str, Any] = {
        "client_id": "id-12345",
        "client_secret": "secret-67890",
        "authorize_url": "https://provider.example.com/o/authorize",
        "access_token_url": "https://provider.example.com/o/token",
        "userinfo_endpoint": "https://provider.example.com/o/userinfo",
        "client_kwargs": {"scope": "openid email profile"},
    }

    if config_overrides is not None:
        base_config.update(config_overrides)

    rtnval = OAuthClient(
        provider_name=provider_name,
        provider_config=base_config,
    )
    return rtnval


# =============================================================================
# Constructor
# =============================================================================


def test_constructor_rejects_empty_provider_name():
    with testbase.raises(ValueError, match="provider name is required"):
        OAuthClient(
            provider_name="",
            provider_config={
                "client_id": "id",
                "client_secret": "secret",
            },
        )

    return


def test_constructor_rejects_whitespace_provider_name():
    with testbase.raises(ValueError, match="provider name is required"):
        OAuthClient(
            provider_name="   ",
            provider_config={
                "client_id": "id",
                "client_secret": "secret",
            },
        )

    return


def test_constructor_rejects_missing_client_id():
    with testbase.raises(ValueError, match="client_id"):
        OAuthClient(
            provider_name="google",
            provider_config={"client_secret": "secret"},
        )

    return


def test_constructor_rejects_empty_client_secret():
    with testbase.raises(ValueError, match="client_secret"):
        OAuthClient(
            provider_name="google",
            provider_config={
                "client_id": "id",
                "client_secret": "   ",
            },
        )

    return


def test_constructor_strips_provider_name():
    client = _make_client(provider_name="  github  ")

    if client.provider_name != "github":
        errmsg = "Expected provider_name 'github', got {!r}".format(
            client.provider_name,
        )
        raise AssertionError(errmsg)

    return


def test_client_id_property_exposes_constructor_value():
    client = _make_client()

    if client.client_id != "id-12345":
        errmsg = "Expected client_id 'id-12345', got {!r}".format(client.client_id)
        raise AssertionError(errmsg)

    return


# =============================================================================
# URL resolvers
# =============================================================================


def test_resolve_authorize_url_prefers_explicit_config():
    client = _make_client()

    url = client._resolve_authorize_url()

    if url != "https://provider.example.com/o/authorize":
        errmsg = "Expected explicit authorize_url, got {!r}".format(url)
        raise AssertionError(errmsg)

    return


def test_resolve_authorize_url_falls_back_to_metadata():
    client = _make_client(
        config_overrides={
            "authorize_url": "",
            "server_metadata_url": "https://provider.example.com/.well-known",
        },
    )

    client._resolve_server_metadata = lambda: {'authorization_endpoint': 'https://provider.example.com/oidc/authorize'}

    url = client._resolve_authorize_url()

    if url != "https://provider.example.com/oidc/authorize":
        errmsg = "Expected metadata fallback, got {!r}".format(url)
        raise AssertionError(errmsg)

    return


def test_resolve_authorize_url_raises_when_no_source():
    client = _make_client(config_overrides={"authorize_url": ""})

    client._resolve_server_metadata = lambda: {}

    with testbase.raises(ValueError, match="authorization endpoint"):
        client._resolve_authorize_url()

    return


def test_resolve_token_url_falls_back_to_metadata():
    client = _make_client(
        config_overrides={
            "access_token_url": "",
        },
    )

    client._resolve_server_metadata = lambda: {'token_endpoint': 'https://provider.example.com/oidc/token'}

    url = client._resolve_token_url()

    if url != "https://provider.example.com/oidc/token":
        errmsg = "Expected metadata fallback, got {!r}".format(url)
        raise AssertionError(errmsg)

    return


def test_resolve_userinfo_url_falls_back_to_api_base():
    client = _make_client(
        provider_name="github",
        config_overrides={
            "userinfo_endpoint": "",
            "api_base_url": "https://api.github.com/",
            "authorize_url": "https://github.com/login/oauth/authorize",
            "access_token_url": "https://github.com/login/oauth/access_token",
            "client_kwargs": {"scope": "user:email"},
        },
    )

    url = client._resolve_userinfo_url()

    if url != "https://api.github.com/user":
        errmsg = "Expected GitHub api_base fallback, got {!r}".format(url)
        raise AssertionError(errmsg)

    return


def test_resolve_userinfo_url_appends_slash_to_api_base():
    client = _make_client(
        config_overrides={
            "userinfo_endpoint": "",
            "api_base_url": "https://api.example.com",  # no trailing slash
        },
    )

    client._resolve_server_metadata = lambda: {}

    url = client._resolve_userinfo_url()

    if url != "https://api.example.com/user":
        errmsg = "Expected api_base with appended slash, got {!r}".format(url)
        raise AssertionError(errmsg)

    return


def test_resolve_userinfo_url_raises_when_no_source():
    client = _make_client(config_overrides={"userinfo_endpoint": ""})

    client._resolve_server_metadata = lambda: {}
    client._provider_config["api_base_url"] = ""

    with testbase.raises(ValueError, match="userinfo endpoint"):
        client._resolve_userinfo_url()

    return


# =============================================================================
# Scope resolution
# =============================================================================


def test_resolve_scope_uses_override():
    client = _make_client()

    scope = client._resolve_scope(override="email")

    if scope != "email":
        errmsg = "Expected override scope, got {!r}".format(scope)
        raise AssertionError(errmsg)

    return


def test_resolve_scope_falls_back_to_config():
    client = _make_client()

    scope = client._resolve_scope()

    if scope != "openid email profile":
        errmsg = "Expected configured scope, got {!r}".format(scope)
        raise AssertionError(errmsg)

    return


def test_resolve_scope_returns_empty_when_no_source():
    client = _make_client(config_overrides={"client_kwargs": {}})

    scope = client._resolve_scope()

    if scope != "":
        errmsg = "Expected empty scope, got {!r}".format(scope)
        raise AssertionError(errmsg)

    return


# =============================================================================
# build_authorization_url
# =============================================================================


def test_build_authorization_url_carries_state_and_nonce():
    client = _make_client()

    url = client.build_authorization_url(
        redirect_uri="https://app.example.com/auth/oauth/callback?provider=google",
        state="state-token-001",
        nonce="nonce-token-001",
    )

    parsed = urlparse(url)
    params = parse_qs(parsed.query)

    if params.get("state") != ["state-token-001"]:
        errmsg = "Expected state param, got {!r}".format(params.get("state"))
        raise AssertionError(errmsg)

    if params.get("nonce") != ["nonce-token-001"]:
        errmsg = "Expected nonce param, got {!r}".format(params.get("nonce"))
        raise AssertionError(errmsg)

    if params.get("client_id") != ["id-12345"]:
        errmsg = "Expected client_id, got {!r}".format(params.get("client_id"))
        raise AssertionError(errmsg)

    if "redirect_uri" not in params:
        errmsg = "Expected redirect_uri in authorization URL"
        raise AssertionError(errmsg)

    return


def test_build_authorization_url_merges_extra_params():
    client = _make_client()

    url = client.build_authorization_url(
        redirect_uri="https://app.example.com/auth/oauth/callback?provider=google",
        state="state-token-002",
        extra_params={
            "access_type": "offline",
            "prompt": "consent",
        },
    )

    parsed = urlparse(url)
    params = parse_qs(parsed.query)

    if params.get("access_type") != ["offline"]:
        errmsg = "Expected access_type=offline, got {!r}".format(
            params.get("access_type"),
        )
        raise AssertionError(errmsg)

    if params.get("prompt") != ["consent"]:
        errmsg = "Expected prompt=consent, got {!r}".format(params.get("prompt"))
        raise AssertionError(errmsg)

    return


def test_build_authorization_url_uses_scope_override():
    client = _make_client()

    url = client.build_authorization_url(
        redirect_uri="https://app.example.com/auth/oauth/callback?provider=google",
        state="state-token-003",
        scope="user:email",
    )

    parsed = urlparse(url)
    params = parse_qs(parsed.query)

    if params.get("scope") != ["user:email"]:
        errmsg = "Expected scope override, got {!r}".format(params.get("scope"))
        raise AssertionError(errmsg)

    return


# =============================================================================
# parse_id_token
# =============================================================================


def test_parse_id_token_rejects_payload_without_id_token():
    client = _make_client()

    with testbase.raises(ValueError, match="no id_token"):
        client.parse_id_token({"access_token": "abc"})

    return


def test_parse_id_token_rejects_empty_id_token():
    client = _make_client()

    with testbase.raises(ValueError, match="no id_token"):
        client.parse_id_token({"id_token": "   "})

    return


def test_parse_id_token_round_trip_validates_signed_jwt():
    """
        End-to-end: sign a JWT with a generated RSA key, construct
        the JWKS that publishes its public half, mock the JWKS HTTP
        fetch, and confirm :meth:`parse_id_token` decodes + validates
        the token cleanly under the in-house JOSE implementation.
    """
    import time

    issuer = "https://provider.example.com"
    client_id = "id-12345"
    nonce_value = "round-trip-nonce"

    claims = {
        "iss": issuer,
        "aud": client_id,
        "nonce": nonce_value,
        "sub": "subject-1",
        "email": "user@example.com",
        "exp": int(time.time()) + 3600,
        "iat": int(time.time()),
    }
    id_token_str, jwks = _make_rs256_id_token(claims, kid="round-trip-key")

    client = _make_client()

    # Stub server metadata + the JWKS HTTP fetch.
    client._resolve_server_metadata = lambda: {'issuer': issuer, 'jwks_uri': 'https://provider.example.com/.well-known/jwks.json'}

    class _StubResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    from ccai.webworks.authentication import oauth as oauth_module

    # http_requests.get is module state, so it has to be restored -- leaving
    # it stubbed would hand the stub to every later test that reaches for
    # HTTP. create_module_patch restores on exit.
    with create_module_patch(oauth_module.http_requests, "get") as http_get:
        http_get.configure(side_effect=lambda url, timeout=None: _StubResponse(jwks))

        decoded = client.parse_id_token(
            {"id_token": id_token_str},
            nonce=nonce_value,
        )

    if decoded.get("sub") != "subject-1":
        errmsg = "Expected sub claim, got {!r}".format(decoded)
        raise AssertionError(errmsg)

    if decoded.get("email") != "user@example.com":
        errmsg = "Expected email claim, got {!r}".format(decoded)
        raise AssertionError(errmsg)

    return


def test_parse_id_token_rejects_wrong_nonce():
    """
        The in-house validator must reject a JWT whose ``nonce`` claim
        doesn't match the value the kickoff handler stored on the state
        cookie.
    """
    import time

    issuer = "https://provider.example.com"
    client_id = "id-12345"

    claims = {
        "iss": issuer,
        "aud": client_id,
        "nonce": "actual-nonce",
        "sub": "subject-1",
        "exp": int(time.time()) + 3600,
        "iat": int(time.time()),
    }
    id_token_str, jwks = _make_rs256_id_token(claims, kid="wrong-nonce-key")

    client = _make_client()

    client._resolve_server_metadata = lambda: {'issuer': issuer, 'jwks_uri': 'https://provider.example.com/.well-known/jwks.json'}

    class _StubResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    from ccai.webworks.authentication import oauth as oauth_module

    # See the note above: module state, so the stub has to be undone.
    raised = False
    with create_module_patch(oauth_module.http_requests, "get") as http_get:
        http_get.configure(side_effect=lambda url, timeout=None: _StubResponse(jwks))

        try:
            client.parse_id_token(
                {"id_token": id_token_str},
                nonce="expected-different-nonce",
            )
        except Exception:
            raised = True

    if not raised:
        errmsg = "Expected parse_id_token to reject nonce mismatch"
        raise AssertionError(errmsg)

    return


def test_parse_id_token_rejects_when_metadata_lacks_jwks_uri():
    client = _make_client(
        config_overrides={
            "server_metadata_url": "https://provider.example.com/.well-known",
        },
    )

    client._resolve_server_metadata = lambda: {'issuer': 'https://provider.example.com'}

    with testbase.raises(ValueError, match="jwks_uri"):
        client.parse_id_token({"id_token": "header.payload.signature"})

    return


# =============================================================================
# fetch_userinfo
# =============================================================================


def test_fetch_userinfo_rejects_payload_without_access_token():
    client = _make_client()

    with testbase.raises(ValueError, match="no access_token"):
        client.fetch_userinfo({"id_token": "abc"})

    return


def test_fetch_userinfo_rejects_empty_access_token():
    client = _make_client()

    with testbase.raises(ValueError, match="no access_token"):
        client.fetch_userinfo({"access_token": "   "})

    return


# =============================================================================
# refresh_token
# =============================================================================


def test_refresh_token_rejects_empty_input():
    client = _make_client()

    with testbase.raises(ValueError, match="non-empty refresh token"):
        client.refresh_token("   ")

    return


# =============================================================================
# State / nonce generators
# =============================================================================


def test_generate_oauth_state_returns_url_safe_token():
    state = generate_oauth_state()

    if not isinstance(state, str):
        errmsg = "Expected str, got {!r}".format(type(state).__name__)
        raise AssertionError(errmsg)

    if len(state) < 32:
        errmsg = "Expected token of length >= 32, got len={}".format(len(state))
        raise AssertionError(errmsg)

    # URL-safe base64 = [A-Za-z0-9_-]
    allowed = set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        "abcdefghijklmnopqrstuvwxyz"
        "0123456789-_"
    )
    if not all(ch in allowed for ch in state):
        errmsg = "State contains non-URL-safe chars: {!r}".format(state)
        raise AssertionError(errmsg)

    return


def test_generate_oauth_state_emits_distinct_values():
    samples = {generate_oauth_state() for _ in range(50)}

    if len(samples) != 50:
        errmsg = "Expected 50 distinct values, got {}".format(len(samples))
        raise AssertionError(errmsg)

    return


def test_generate_oauth_nonce_emits_distinct_values():
    samples = {generate_oauth_nonce() for _ in range(50)}

    if len(samples) != 50:
        errmsg = "Expected 50 distinct values, got {}".format(len(samples))
        raise AssertionError(errmsg)

    return


# =============================================================================
# Discovery / JWKS document cache
# =============================================================================


class _CountingHttp:
    """
        Stand-in for ``requests.get`` that serves canned JSON documents
        by URL and counts the fetches.
    """

    def __init__(self, documents: Dict[str, Any]):
        self.documents = documents
        self.calls: List[str] = []

    def get(self, url, timeout=None):
        self.calls.append(url)
        payload = self.documents[url]

        class _Response:
            def raise_for_status(self):
                return None

            def json(self):
                return payload

        return _Response()


def test_fetch_provider_document_is_fetched_once_within_ttl():
    """
        A discovery or JWKS document is fetched once and then served from
        the cache, instead of costing a network round trip per login.
    """
    from ccai.webworks.authentication import oauth as oauth_module

    oauth_module.clear_provider_document_cache()

    url = "https://cache-once.example.com/.well-known/openid-configuration"
    http = _CountingHttp({url: {"issuer": "https://cache-once.example.com"}})

    with create_module_patch(oauth_module.http_requests, "get") as http_get:
        http_get.configure(side_effect=http.get)

        first = oauth_module.fetch_provider_document(url)
        second = oauth_module.fetch_provider_document(url)

    if first != second or first.get("issuer") != "https://cache-once.example.com":
        errmsg = "Expected the same document twice, got {!r} and {!r}".format(first, second)
        raise AssertionError(errmsg)

    if len(http.calls) != 1:
        errmsg = "Expected one fetch, got {}".format(len(http.calls))
        raise AssertionError(errmsg)

    return


def test_fetch_provider_document_force_refresh_fetches_again():
    """
        ``force_refresh`` bypasses a fresh cache entry.
    """
    from ccai.webworks.authentication import oauth as oauth_module

    oauth_module.clear_provider_document_cache()

    url = "https://cache-refresh.example.com/jwks.json"
    http = _CountingHttp({url: {"keys": []}})

    with create_module_patch(oauth_module.http_requests, "get") as http_get:
        http_get.configure(side_effect=http.get)

        oauth_module.fetch_provider_document(url)
        oauth_module.fetch_provider_document(url, force_refresh=True)

    if len(http.calls) != 2:
        errmsg = "Expected two fetches, got {}".format(len(http.calls))
        raise AssertionError(errmsg)

    return


def test_server_metadata_is_shared_between_client_instances():
    """
        A client instance is built per request; the discovery document
        must not be fetched again for each one.
    """
    from ccai.webworks.authentication import oauth as oauth_module

    oauth_module.clear_provider_document_cache()

    url = "https://cache-shared.example.com/.well-known/openid-configuration"
    http = _CountingHttp({url: {"authorization_endpoint": "https://cache-shared.example.com/authorize"}})

    config = {
        "client_id": "id-1",
        "client_secret": "secret-1",
        "server_metadata_url": url,
    }

    with create_module_patch(oauth_module.http_requests, "get") as http_get:
        http_get.configure(side_effect=http.get)

        first_url = OAuthClient("provider", config)._resolve_authorize_url()
        second_url = OAuthClient("provider", config)._resolve_authorize_url()

    if first_url != "https://cache-shared.example.com/authorize" or second_url != first_url:
        errmsg = "Expected the advertised authorize URL, got {!r} and {!r}".format(first_url, second_url)
        raise AssertionError(errmsg)

    if len(http.calls) != 1:
        errmsg = "Expected one discovery fetch for two clients, got {}".format(len(http.calls))
        raise AssertionError(errmsg)

    return


def test_parse_id_token_refetches_jwks_after_provider_key_rotation():
    """
        When an id_token does not verify against the cached JWKS, the
        JWKS is fetched again once, which picks up a rotated key.
    """
    import time

    from ccai.webworks.authentication import oauth as oauth_module

    oauth_module.clear_provider_document_cache()

    issuer = "https://rotation.example.com"
    jwks_uri = "https://rotation.example.com/jwks.json"
    client_id = "id-12345"

    claims = {
        "iss": issuer,
        "aud": client_id,
        "sub": "subject-1",
        "exp": int(time.time()) + 3600,
        "iat": int(time.time()),
    }

    _, old_jwks = _make_rs256_id_token(claims, kid="old-key")
    id_token_str, new_jwks = _make_rs256_id_token(claims, kid="new-key")

    http = _CountingHttp({jwks_uri: old_jwks})

    client = _make_client()
    client._resolve_server_metadata = lambda: {"issuer": issuer, "jwks_uri": jwks_uri}

    with create_module_patch(oauth_module.http_requests, "get") as http_get:
        http_get.configure(side_effect=http.get)

        # Prime the cache with the keys from before the rotation
        oauth_module.fetch_provider_document(jwks_uri)

        # The provider rotates its signing key
        http.documents[jwks_uri] = new_jwks

        decoded = client.parse_id_token({"id_token": id_token_str})

    if decoded.get("sub") != "subject-1":
        errmsg = "Expected the token signed with the rotated key to verify, got {!r}".format(decoded)
        raise AssertionError(errmsg)

    if len(http.calls) != 2:
        errmsg = "Expected the JWKS to be fetched again once, got {} fetches".format(len(http.calls))
        raise AssertionError(errmsg)

    return


def test_parse_id_token_rejects_token_without_exp():
    """
        MYT-676: an ID token without ``exp`` (REQUIRED by OIDC Core 2) is
        refused even though its signature, issuer and audience are valid.
    """
    import time

    issuer = "https://provider.example.com"
    client_id = "id-12345"

    claims = {
        "iss": issuer,
        "aud": client_id,
        "sub": "subject-1",
        "iat": int(time.time()),
    }
    id_token_str, jwks = _make_rs256_id_token(claims, kid="no-exp-key")

    client = _make_client()
    client._resolve_server_metadata = lambda: {'issuer': issuer, 'jwks_uri': 'https://provider.example.com/.well-known/jwks.json'}

    class _StubResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    from ccai.webworks.authentication import oauth as oauth_module
    from ccai.webworks.security import jsonwebtoken

    raised = False
    with create_module_patch(oauth_module.http_requests, "get") as http_get:
        http_get.configure(side_effect=lambda url, timeout=None: _StubResponse(jwks))

        try:
            client.parse_id_token({"id_token": id_token_str})
        except jsonwebtoken.JoseError:
            raised = True

    if not raised:
        raise AssertionError("parse_id_token accepted an ID token without an 'exp' claim")

    return
