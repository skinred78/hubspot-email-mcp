"""HubSpot Email MCP Server - Create marketing emails from documents"""
import base64
import html as _html
import json
import os
import hashlib
import re
import secrets
import time
from pathlib import Path
from typing import Dict, List, Tuple, Optional
from datetime import datetime, timezone
import logging

import requests
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import qn
import markdown
from PIL import Image
from io import BytesIO
from mcp.server.fastmcp import FastMCP

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
_MAX_PENDING_SIGNINS = 1000  # sign-ins started but not finished (10-minute expiry)


_MIN_PERSON_KEY_LEN = 32
_PERSON_NAME_RE = re.compile(r"[a-z][a-z0-9._-]{0,39}")
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


def _parse_person_keys(raw: str) -> Dict[str, str]:
    """Parse "name=hash" entries. A malformed or repeated entry is skipped with a warning that
    names its position and never prints the hash."""
    keys: Dict[str, str] = {}
    for i, entry in enumerate(re.split(r"[,;\n]", raw or ""), start=1):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, key_hash = entry.partition("=")
        name, key_hash = name.strip().lower(), key_hash.strip().lower()
        if not sep or not _PERSON_NAME_RE.fullmatch(name) or not _SHA256_HEX_RE.fullmatch(key_hash):
            logger.warning(f"HUBSPOT_EMAIL_MCP_PERSON_KEYS entry {i} is not 'name=<64 hex characters>'; skipped")
            continue
        if name in keys:
            logger.warning(f"HUBSPOT_EMAIL_MCP_PERSON_KEYS has the name '{name}' twice; the later entry is skipped")
            continue
        if key_hash in keys.values():
            logger.warning(f"HUBSPOT_EMAIL_MCP_PERSON_KEYS entry {i} ('{name}') repeats another entry's key; skipped")
            continue
        keys[name] = key_hash
    if keys:
        logger.info(f"Per-person keys loaded for: {', '.join(sorted(keys))}")
    return keys


_GUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


class _MicrosoftRefused(Exception):
    """Microsoft's token endpoint refused the code exchange."""


def _microsoft_error(r) -> str:
    """HTTP status, Microsoft's error name and its AADSTS codes. Nothing from the request."""
    try:
        body = r.json()
    except ValueError:
        body = {}
    name = body.get("error") if isinstance(body.get("error"), str) else "unknown"
    codes = [f"AADSTS{int(c)}" for c in (body.get("error_codes") or []) if str(c).isdigit()][:3]
    return " ".join([f"HTTP {r.status_code}", re.sub(r"[^a-z_]", "", name.lower())[:40] or "unknown", *codes])


class _SimpleOAuthProvider:
    """Minimal in-memory OAuth 2.0 authorization server for Claude.ai connector auth.

    Supports dynamic client registration and the authorization code + PKCE flow.
    Sign-in gate (card vrpeng5, Nov 2026): the authorize step sends the person to
    Microsoft 365 (Entra ID) sign-in, and a code is issued only when the signed-in
    account is in the HUBSPOT_EMAIL_MCP_ALLOWED_ACCOUNTS allow-list. Registration stays
    open (Claude.ai needs it) but grants nothing on its own. If the sign-in settings are
    missing, OAuth sign-in fails closed; the static bearer token path still works.
    Every access or refresh token carries the signed-in account (`subject`) and is
    re-checked against the allow-list on each use, so tokens issued before the gate
    (no account) and accounts removed from the allow-list stop working.

    State lives in memory. Set HUBSPOT_EMAIL_MCP_STATE_PATH (to a file on a durable
    Railway volume) to persist registrations + tokens across restarts; otherwise they
    are lost on restart and every OAuth client must remove-and-re-add the connector.
    """

    def __init__(self) -> None:
        self._clients: dict = {}
        self._codes: dict = {}
        self._access_tokens: dict = {}
        self._refresh_tokens: dict = {}
        # Optional pre-shared static bearer for non-interactive clients (e.g. run-queue
        # sub-agents) that cannot complete a browser OAuth flow. When set, a request
        # presenting `Authorization: Bearer <this>` authenticates directly — no /authorize,
        # no /callback. The interactive Claude.ai OAuth path is unaffected. Read-only at the
        # transport layer; tool-level behaviour is identical to an OAuth-authenticated client.
        self._static_token = os.environ.get("HUBSPOT_EMAIL_MCP_STATIC_TOKEN", "").strip()
        # Named per-person keys (task VND-15): HUBSPOT_EMAIL_MCP_PERSON_KEYS holds entries
        # "name=<sha256 hex of the key>", separated by commas, semicolons or new lines. Only the
        # hash is stored on the server; the key itself is never set here. A request whose bearer
        # key hashes to an entry is accepted and audited as "key:<name>". Removing an entry
        # removes that one key.
        self._person_keys = _parse_person_keys(os.environ.get("HUBSPOT_EMAIL_MCP_PERSON_KEYS", ""))
        # Optional durable store for OAuth registrations + tokens. Without it, the dicts
        # above live only in memory and every Railway restart/redeploy wipes them, forcing
        # each Claude.ai / Desktop user to remove-and-re-add the connector. Point
        # HUBSPOT_EMAIL_MCP_STATE_PATH at a file on a mounted Railway volume and the state
        # survives restarts (users stay connected). Unset = in-memory only (unchanged
        # local/stdio behaviour). Auth codes are intentionally NOT persisted: single-use,
        # 5-minute TTL, harmless to lose.
        self._state_path = os.environ.get("HUBSPOT_EMAIL_MCP_STATE_PATH", "").strip()
        # Sign-in gate settings. Tenant ID is the directory GUID, not a domain name.
        self._server_url = os.environ.get("SERVER_URL", "").strip().rstrip("/")
        self._entra_tenant = os.environ.get("HUBSPOT_EMAIL_MCP_ENTRA_TENANT_ID", "").strip()
        self._entra_client_id = os.environ.get("HUBSPOT_EMAIL_MCP_ENTRA_CLIENT_ID", "").strip()
        self._entra_client_secret = os.environ.get("HUBSPOT_EMAIL_MCP_ENTRA_CLIENT_SECRET", "").strip()
        # Leave unset in production. The local tests point it at a stand-in sign-in service.
        self._entra_authority = os.environ.get(
            "HUBSPOT_EMAIL_MCP_ENTRA_AUTHORITY", "https://login.microsoftonline.com"
        ).strip().rstrip("/")
        self._allowed_accounts = {
            a.strip().lower()
            for a in os.environ.get("HUBSPOT_EMAIL_MCP_ALLOWED_ACCOUNTS", "").split(",")
            if a.strip()
        }
        # A client registered by anyone could otherwise send an allowed person's code to
        # its own address (a phishing link). Codes go only to these exact callback addresses,
        # or to a loopback address on this machine (Claude Code and other local clients).
        self._allowed_redirects = {
            u.strip()
            for u in os.environ.get(
                "HUBSPOT_EMAIL_MCP_ALLOWED_REDIRECTS",
                "https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback",
            ).split(",")
            if u.strip()
        }
        self._pending: dict = {}  # Microsoft sign-ins in progress, keyed by state; memory only
        if _GUID_RE.fullmatch(self._entra_client_secret):
            # Azure shows a secret's ID beside its value; the ID never works as the secret (5 Dec 2026).
            logger.warning(
                "HUBSPOT_EMAIL_MCP_ENTRA_CLIENT_SECRET looks like the secret's ID, not its value. "
                "Microsoft sign-in will fail. Make a new client secret in Entra and copy its Value column."
            )
        if not self.signin_configured:
            logger.warning(
                "Sign-in gate not configured (Entra tenant/client/secret or allowed accounts missing): "
                "OAuth sign-in is refused for everyone; the static bearer token still works."
            )
        self._load_state()

    @property
    def signin_configured(self) -> bool:
        from urllib.parse import urlparse
        authority = urlparse(self._entra_authority)
        # Plain http is accepted only for a loopback stand-in (the local tests).
        authority_ok = authority.scheme == "https" or (
            authority.scheme == "http" and authority.hostname in _LOOPBACK_HOSTS)
        return bool(self._server_url and self._entra_tenant and self._entra_client_id
                    and self._entra_client_secret and self._allowed_accounts and authority_ok)

    def _redirect_allowed(self, redirect_uri: str) -> bool:
        from urllib.parse import urlparse
        u = urlparse(redirect_uri)
        if u.scheme == "http" and u.hostname in _LOOPBACK_HOSTS:
            return True
        return redirect_uri in self._allowed_redirects

    def _account_allowed(self, account) -> bool:
        return bool(account) and account in self._allowed_accounts

    @property
    def _callback_url(self) -> str:
        return f"{self._server_url}/oauth/microsoft/callback"

    @property
    def _entra_base(self) -> str:
        return f"{self._entra_authority}/{self._entra_tenant}"

    def _load_state(self) -> None:
        """Rehydrate clients + tokens from the state file, if configured and present."""
        if not self._state_path:
            return
        try:
            with open(self._state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            logger.warning("OAuth state unreadable at %s (%s); starting empty", self._state_path, exc)
            return
        from mcp.shared.auth import OAuthClientInformationFull
        from mcp.server.auth.provider import AccessToken, RefreshToken
        try:
            self._clients = {
                cid: OAuthClientInformationFull(**c)
                for cid, c in data.get("clients", {}).items()
            }
            self._access_tokens = {
                tok: AccessToken(**a) for tok, a in data.get("access_tokens", {}).items()
            }
            self._refresh_tokens = {
                tok: RefreshToken(**r) for tok, r in data.get("refresh_tokens", {}).items()
            }
        except Exception as exc:  # never let malformed state crash startup
            logger.warning("OAuth state at %s failed to parse (%s); starting empty", self._state_path, exc)
            self._clients, self._access_tokens, self._refresh_tokens = {}, {}, {}
            return
        logger.info(
            "Loaded persisted OAuth state: %d client(s), %d access token(s), %d refresh token(s)",
            len(self._clients), len(self._access_tokens), len(self._refresh_tokens),
        )

    def _save_state(self) -> None:
        """Atomically write clients + tokens to the state file, if configured.

        Called after every mutation. The write is small and infrequent (one per connector
        auth / token refresh), so a synchronous write-through is fine for a single-replica
        service. os.replace makes the swap atomic, so a crash mid-write cannot corrupt the
        file. Assumes a single writer (one worker/replica).
        """
        if not self._state_path:
            return
        data = {
            "clients": {cid: c.model_dump(mode="json") for cid, c in self._clients.items()},
            "access_tokens": {tok: a.model_dump(mode="json") for tok, a in self._access_tokens.items()},
            "refresh_tokens": {tok: r.model_dump(mode="json") for tok, r in self._refresh_tokens.items()},
        }
        try:
            parent = os.path.dirname(self._state_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = f"{self._state_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, self._state_path)
        except OSError as exc:
            logger.warning("Failed to persist OAuth state to %s: %s", self._state_path, exc)

    async def get_client(self, client_id: str):
        return self._clients.get(client_id)

    async def register_client(self, client_info) -> None:
        self._clients[client_info.client_id] = client_info
        self._save_state()

    async def authorize(self, client, params) -> str:
        """Send the person to Microsoft sign-in. No code is issued here.

        The code is issued in complete_sign_in(), after Microsoft confirms the account
        and the account is on the allow-list.
        """
        from urllib.parse import urlencode, urlparse
        from mcp.server.auth.provider import AuthorizeError
        if not self.signin_configured:
            raise AuthorizeError("access_denied", "Sign-in is not configured on this server.")
        if not self._redirect_allowed(str(params.redirect_uri)):
            audit_log({"event": "sign_in", "status": "refused", "reason": "redirect address not allowed",
                       "redirect_host": urlparse(str(params.redirect_uri)).hostname,
                       "client_id": client.client_id, "account": None})
            raise AuthorizeError("access_denied", "This client's redirect address is not allowed.")
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v["expires_at"] > now}
        if len(self._pending) >= _MAX_PENDING_SIGNINS:
            raise AuthorizeError("temporarily_unavailable", "Too many sign-ins in progress. Try again shortly.")
        key = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(16)
        self._pending[key] = {"client_id": client.client_id, "params": params,
                              "nonce": nonce, "expires_at": now + 600}
        query = urlencode({
            "client_id": self._entra_client_id,
            "response_type": "code",
            "redirect_uri": self._callback_url,
            "response_mode": "query",
            "scope": "openid profile",
            "state": key,
            "nonce": nonce,
            "prompt": "select_account",
        })
        return f"{self._entra_base}/oauth2/v2.0/authorize?{query}"

    async def _redeem_microsoft_code(self, code: str) -> dict:
        """Exchange Microsoft's code for an ID token and return its claims.

        The ID token comes straight from Microsoft's token endpoint over TLS, in exchange
        for this app's client secret, so its signature is not separately checked (OpenID
        Connect Core 3.1.3.7 allows this for the code flow). Its claims are checked in
        _account_from_claims().
        """
        import httpx
        async with httpx.AsyncClient(timeout=15) as http:
            r = await http.post(f"{self._entra_base}/oauth2/v2.0/token", data={
                "client_id": self._entra_client_id,
                "client_secret": self._entra_client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._callback_url,
                "scope": "openid profile",
            })
        if r.status_code >= 400:
            raise _MicrosoftRefused(_microsoft_error(r))
        payload = r.json()["id_token"].split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))

    def _account_from_claims(self, claims: dict, nonce: str) -> Optional[str]:
        """Return the lower-case account name if the ID token is for this app and tenant."""
        if claims.get("aud") != self._entra_client_id:
            return None
        if claims.get("tid") != self._entra_tenant:
            return None
        if claims.get("iss") != f"{self._entra_base}/v2.0":
            return None
        if claims.get("nonce") != nonce:
            return None
        if float(claims.get("exp", 0)) < time.time():
            return None
        # preferred_username is the sign-in name (UPN). Only directory admins can change it;
        # the optional `email` claim is not used because it can be unverified.
        account = claims.get("preferred_username") or ""
        return account.strip().lower() or None

    async def complete_sign_in(self, request):
        """Microsoft redirects here after sign-in. Issue the MCP code only to an allowed account."""
        from starlette.responses import PlainTextResponse, RedirectResponse
        from mcp.server.auth.provider import AuthorizationCode, construct_redirect_uri
        q = request.query_params
        pending = self._pending.pop(q.get("state", ""), None)
        if pending is None or pending["expires_at"] < time.time():
            return PlainTextResponse(
                "This sign-in link has expired or is not valid. Start again from Claude.", status_code=400)
        if q.get("error") or not q.get("code"):
            audit_log({"event": "sign_in", "status": "refused", "reason": f"microsoft: {q.get('error', 'no code')}",
                       "client_id": pending["client_id"], "account": None})
            return PlainTextResponse("Sign-in did not complete.", status_code=403)
        try:
            claims = await self._redeem_microsoft_code(q["code"])
        except Exception as exc:
            # Microsoft's error name and AADSTS code only: never the code, the secret or the reply text.
            detail = str(exc) if isinstance(exc, _MicrosoftRefused) else type(exc).__name__
            logger.warning("Microsoft code exchange failed: %s", detail)
            audit_log({"event": "sign_in", "status": "refused", "reason": f"code exchange failed: {detail}",
                       "client_id": pending["client_id"], "account": None})
            return PlainTextResponse("Sign-in could not be confirmed with Microsoft.", status_code=403)
        account = self._account_from_claims(claims, pending["nonce"])
        if not self._account_allowed(account):
            audit_log({"event": "sign_in", "status": "refused",
                       "reason": "token check failed" if account is None else "account not on allow-list",
                       "client_id": pending["client_id"], "account": account})
            return PlainTextResponse(
                "This account is not allowed to use the HubSpot email server. Ask the person who manages this server for access.",
                status_code=403)
        params = pending["params"]
        code = secrets.token_urlsafe(32)
        self._codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + 300,
            client_id=pending["client_id"],
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=account,
        )
        audit_log({"event": "sign_in", "status": "ok", "client_id": pending["client_id"], "account": account})
        return RedirectResponse(
            construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state), status_code=302)

    async def load_authorization_code(self, client, authorization_code: str):
        return self._codes.get(authorization_code)

    async def exchange_authorization_code(self, client, authorization_code):
        from mcp.server.auth.provider import AccessToken, RefreshToken
        from mcp.shared.auth import OAuthToken
        self._codes.pop(authorization_code.code, None)
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        self._access_tokens[access] = AccessToken(
            token=access,
            client_id=client.client_id,
            scopes=authorization_code.scopes,
            expires_at=None,
            resource=authorization_code.resource,
            subject=authorization_code.subject,
        )
        self._refresh_tokens[refresh] = RefreshToken(
            token=refresh,
            client_id=client.client_id,
            scopes=authorization_code.scopes,
            subject=authorization_code.subject,
        )
        self._save_state()
        return OAuthToken(
            access_token=access,
            token_type="bearer",
            refresh_token=refresh,
            scope=" ".join(authorization_code.scopes) if authorization_code.scopes else None,
        )

    async def load_refresh_token(self, client, refresh_token: str):
        existing = self._refresh_tokens.get(refresh_token)
        if existing is not None and not self._account_allowed(existing.subject):
            return None  # issued before the sign-in gate, or account removed from the allow-list
        return existing

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        from mcp.server.auth.provider import AccessToken, RefreshToken
        from mcp.shared.auth import OAuthToken
        self._refresh_tokens.pop(refresh_token.token, None)
        access = secrets.token_urlsafe(32)
        new_refresh = secrets.token_urlsafe(32)
        effective_scopes = scopes or refresh_token.scopes
        self._access_tokens[access] = AccessToken(
            token=access, client_id=client.client_id, scopes=effective_scopes, expires_at=None,
            subject=refresh_token.subject,
        )
        self._refresh_tokens[new_refresh] = RefreshToken(
            token=new_refresh, client_id=client.client_id, scopes=effective_scopes,
            subject=refresh_token.subject,
        )
        self._save_state()
        return OAuthToken(access_token=access, token_type="bearer", refresh_token=new_refresh)

    async def load_access_token(self, token: str):
        existing = self._access_tokens.get(token)
        if existing is not None:
            if not self._account_allowed(existing.subject):
                return None  # issued before the sign-in gate, or account removed from the allow-list
            return existing
        # Headless / service-token path: a pre-shared static bearer that bypasses the
        # interactive browser OAuth flow. Constant-time compare to avoid timing leaks.
        if self._static_token and secrets.compare_digest(token.encode("utf-8"), self._static_token.encode("utf-8")):
            from mcp.server.auth.provider import AccessToken
            return AccessToken(
                token=token,
                client_id="headless-service",
                scopes=[],
                expires_at=None,
                subject="static-token",
            )
        name = self._person_key_name(token)
        if name:
            from mcp.server.auth.provider import AccessToken
            return AccessToken(token=token, client_id="person-key", scopes=[], expires_at=None, subject=f"key:{name}")
        return None

    def _person_key_name(self, token: str):
        """The name of the per-person key this bearer matches, or None. Keys shorter than
        _MIN_PERSON_KEY_LEN are never accepted. Every entry is compared, in constant time."""
        if not self._person_keys or len(token) < _MIN_PERSON_KEY_LEN:
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        match = None
        for name, key_hash in self._person_keys.items():
            if secrets.compare_digest(digest, key_hash):
                match = name
        return match

    async def revoke_token(self, token) -> None:
        from mcp.server.auth.provider import AccessToken
        if isinstance(token, AccessToken):
            self._access_tokens.pop(token.token, None)
        else:
            self._refresh_tokens.pop(token.token, None)
        self._save_state()


class _AuditedFastMCP(FastMCP):
    """FastMCP that writes one audit line per tool call, read or write, with the caller's account."""

    async def call_tool(self, name, arguments):
        try:
            result = await super().call_tool(name, arguments)
        except Exception as exc:
            audit_log({"event": "tool_call", "tool": name, "status": "error", "error": str(exc)[:300]})
            raise
        audit_log({"event": "tool_call", "tool": name, "status": "ok"})
        return result


# Initialize FastMCP — with OAuth if SERVER_URL is set (remote/Claude.ai), plain otherwise (stdio/local).
_SERVER_URL = os.environ.get("SERVER_URL", "")
if _SERVER_URL:
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
    from mcp.server.transport_security import TransportSecuritySettings
    _oauth_provider = _SimpleOAuthProvider()
    mcp = _AuditedFastMCP(
        "hubspot-email",
        auth_server_provider=_oauth_provider,
        auth=AuthSettings(
            issuer_url=_SERVER_URL,
            resource_server_url=_SERVER_URL,
            client_registration_options=ClientRegistrationOptions(enabled=True),
        ),
        # Configuring auth auto-enables DNS-rebinding protection with a localhost-only
        # host allowlist, which 421s the Railway proxy's Host header. The real threat
        # model (a browser rebinding DNS to a localhost server) doesn't apply to a public
        # TLS server gated by OAuth, so disable it.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        # Stateless HTTP: each request gets a fresh transport that is dropped when the
        # request ends. In the default stateful mode the session manager keeps every
        # session in memory until the client sends DELETE, which Claude.ai clients rarely
        # do, so memory grew about 20 MB a day on Railway (Nov 2026). No tool here uses
        # a session (no Context, sampling, elicitation or progress), so nothing is lost.
        stateless_http=True,
    )
else:
    mcp = _AuditedFastMCP("hubspot-email", stateless_http=True)


@mcp.custom_route("/health", methods=["GET"])
async def _health_check(request):
    """Unauthenticated health check for Railway. custom_route bypasses OAuth.

    The OAuth-enabled streamable-http app only serves /mcp + the OAuth endpoints,
    so without this explicit route Railway's /health probe 404s and fails the deploy.
    """
    from starlette.responses import PlainTextResponse
    return PlainTextResponse("ok")


if _SERVER_URL:
    @mcp.custom_route("/oauth/microsoft/callback", methods=["GET"])
    async def _microsoft_callback(request):
        """Microsoft sign-in returns here; the provider checks the account and the allow-list."""
        return await _oauth_provider.complete_sign_in(request)


# Global configuration
config = {}
brand_guidelines = {}


def load_config():
    """Load configuration from a JSON file (local) or individual env vars (remote/Railway)."""
    global config, brand_guidelines
    config_path = os.environ.get("HUBSPOT_EMAIL_MCP_CONFIG")

    if config_path:
        with open(config_path, 'r') as f:
            config = json.load(f)
    else:
        # Env-var config path — used by Railway and other remote deployments.
        # Set HUBSPOT_API_KEY and optionally HUBSPOT_BRANDS_JSON (a JSON object string).
        api_key = os.environ.get("HUBSPOT_API_KEY", "")
        if not api_key:
            raise ValueError(
                "Either HUBSPOT_EMAIL_MCP_CONFIG (file path) or HUBSPOT_API_KEY must be set"
            )
        config["hubspot_api_key"] = api_key
        brands_json = os.environ.get("HUBSPOT_BRANDS_JSON", "{}")
        try:
            config["brands"] = json.loads(brands_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"HUBSPOT_BRANDS_JSON is not valid JSON: {exc}") from exc
        config["audit_log_path"] = os.environ.get("HUBSPOT_AUDIT_LOG_PATH", "")
        config["file_folder_path"] = os.environ.get("HUBSPOT_FILE_FOLDER_PATH", "/email-images")

    # hubspot_api_key is the only hard requirement. file_folder_path is only used by
    # the legacy local-file path (create_marketing_email); the remote inline tool
    # (create_email_draft) does not need it, so default it rather than require it.
    if "hubspot_api_key" not in config:
        raise ValueError("Missing required config field: hubspot_api_key")
    config.setdefault("file_folder_path", "/email-images")

    # Optional: brand -> {business_unit_id, name_prefix?} map for multi-BU routing.
    # Optional: audit_log_path for the structured per-call attribution log (decision #6).
    config.setdefault("brands", {})
    config.setdefault("audit_log_path", "")

    # Load brand guidelines if specified
    brand_guidelines_path = config.get("brand_guidelines_path")
    if brand_guidelines_path:
        try:
            # Support both absolute and relative paths
            if not os.path.isabs(brand_guidelines_path) and config_path:
                config_dir = os.path.dirname(config_path)
                brand_guidelines_path = os.path.join(config_dir, brand_guidelines_path)

            with open(brand_guidelines_path, 'r') as f:
                brand_guidelines = json.load(f)
            logger.info(f"Brand guidelines loaded from: {brand_guidelines_path}")
        except Exception as e:
            logger.warning(f"Failed to load brand guidelines: {e}")
            brand_guidelines = {}
    else:
        logger.info("No brand guidelines specified, using default styles")
        brand_guidelines = {}

    logger.info("Configuration loaded successfully")


def get_hubspot_headers() -> Dict[str, str]:
    """Get HubSpot API headers"""
    return {
        "Authorization": f"Bearer {config['hubspot_api_key']}",
        "Content-Type": "application/json"
    }


def _caller_identity() -> Dict:
    """The signed-in account and client behind the current request, for the audit log.

    `account` is the Microsoft account for an OAuth sign-in, "static-token" for the static
    bearer token, and None when there is no signed-in request (local stdio use).
    """
    try:
        from mcp.server.auth.middleware.auth_context import get_access_token
        tok = get_access_token()
    except Exception:
        tok = None
    if tok is None:
        return {"account": None}
    return {"account": tok.subject, "client_id": tok.client_id}


def audit_log(event: Dict) -> None:
    """
    Append a structured JSON line to the audit log.

    Under the shared service-account token model (architecture decision #6), HubSpot's
    own audit trail attributes every draft to the service account. This log is the ONLY
    place per-user / per-brand attribution survives, so it is written on every draft call.

    Always stamps `ts` (UTC ISO 8601). Falls back to stderr logging if no audit_log_path
    is configured or the write fails — auditing must never silently disappear.
    """
    event = {"ts": datetime.now(timezone.utc).isoformat(), **_caller_identity(), **event}
    line = json.dumps(event, ensure_ascii=False)
    path = config.get("audit_log_path")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            return
        except Exception as e:
            logger.error(f"Audit log write failed ({path}): {e}")
    # Fallback: at least emit it to the process log so the host can capture it.
    logger.info(f"AUDIT {line}")


def resolve_business_unit(brand: Optional[str]) -> Optional[str]:
    """
    Map a brand key (e.g. 'edanz') to a HubSpot businessUnitId from config['brands'].

    Returns None when no brand is given or no mapping exists (single-BU / default portal).
    Raises if a brand IS given but unknown — fail loud rather than silently draft into the
    wrong business unit.
    """
    if not brand:
        return None
    brands = config.get("brands", {})
    if brand not in brands:
        raise ValueError(
            f"Unknown brand '{brand}'. Configured brands: {sorted(brands.keys()) or '(none)'}"
        )
    return brands[brand].get("business_unit_id")


_portal_id_cache: Optional[str] = None


def get_portal_id() -> str:
    """
    Return the HubSpot portal (hub) ID, used to build the draft edit URL.

    The marketing-email create response does NOT include portalId, which produced a broken
    '/email//edit/...' link. Resolve it once via the account-info API and cache it. Prefers
    an explicit config['portal_id'] if set; degrades to '' on failure (URL still usable minus
    the portal segment).
    """
    global _portal_id_cache
    if _portal_id_cache is not None:
        return _portal_id_cache
    if config.get("portal_id"):
        _portal_id_cache = str(config["portal_id"])
        return _portal_id_cache
    try:
        r = requests.get("https://api.hubapi.com/account-info/v3/details",
                         headers=get_hubspot_headers(), timeout=30)
        r.raise_for_status()
        _portal_id_cache = str(r.json().get("portalId", ""))
    except Exception as e:
        logger.warning(f"Could not resolve portal ID for draft URL: {e}")
        _portal_id_cache = ""
    return _portal_id_cache


def apply_iwt_content_formatting(html: str) -> str:
    """
    Apply content formatting patterns to HTML

    This includes:
    - Adding spacing between paragraphs
    - Adding spacing to list items (except last)
    - Replacing NAME with personalization tokens
    - Adding inline styles to headings
    - Adding spacing around headings

    Args:
        html: The HTML content string

    Returns:
        HTML with content formatting applied
    """
    import re

    # Replace "NAME" or "NAME," with personalization token
    # Pattern matches NAME at start of paragraph, case-insensitive
    # Use a placeholder to prevent escaping later
    html = re.sub(
        r'<p>\s*NAME\s*,?\s*</p>',
        r'<p>__PERSONALIZATION_TOKEN__,</p>',
        html,
        flags=re.IGNORECASE
    )

    # Add inline styles to headings based on brand guidelines
    if brand_guidelines:
        typography = brand_guidelines.get("typography", {})
        colors = brand_guidelines.get("colors", {})

        # H1 styling
        if typography.get("headingOneFont") and typography.get("headingOneSize"):
            h1_styles = [
                f"font-family: {typography['headingOneFont']}",
                f"font-size: {typography['headingOneSize']}px"
            ]
            if typography.get("headingLineHeight"):
                h1_styles.append(f"line-height: {typography['headingLineHeight']}")
            if colors.get("text"):
                h1_styles.append(f"color: {colors['text']}")

            h1_style_attr = "; ".join(h1_styles)
            html = re.sub(r'<h1>([^<]+)</h1>', rf'<h1 style="{h1_style_attr}">\1</h1>', html)

        # H2 styling
        if typography.get("headingTwoFont") and typography.get("headingTwoSize"):
            h2_styles = [
                f"font-family: {typography['headingTwoFont']}",
                f"font-size: {typography['headingTwoSize']}px"
            ]
            if typography.get("headingLineHeight"):
                h2_styles.append(f"line-height: {typography['headingLineHeight']}")
            if colors.get("text"):
                h2_styles.append(f"color: {colors['text']}")

            h2_style_attr = "; ".join(h2_styles)
            html = re.sub(r'<h2>([^<]+)</h2>', rf'<h2 style="{h2_style_attr}">\1</h2>', html)

    # Add spacing around headings first (before and after)
    # Add <p>&nbsp;</p> before h1/h2
    html = re.sub(r'(<h[12]\s)', r'<p>&nbsp;</p>\n\1', html)
    # Add <p>&nbsp;</p> after h1/h2
    html = re.sub(r'(</h[12]>)', r'\1\n<p>&nbsp;</p>', html)

    # Add spacing between paragraphs (insert <p>&nbsp;</p> between </p> and <p>)
    # But not if there's already a space, and not before/after headings
    html = re.sub(
        r'</p>\s*<p>(?!&nbsp;)',
        r'</p>\n<p>&nbsp;</p>\n<p>',
        html
    )

    # Add padding to list items (except the last one in each list)
    # Find all <ul> or <ol> blocks and process them
    def add_list_spacing(match):
        list_content = match.group(0)
        # Find all <li> tags
        li_tags = re.findall(r'<li[^>]*>.*?</li>', list_content, re.DOTALL)
        if len(li_tags) <= 1:
            return list_content  # Don't modify single-item lists

        # Add padding to all but the last item
        for i, li_tag in enumerate(li_tags[:-1]):  # All except last
            if 'style=' not in li_tag:
                # Add style attribute
                modified_li = li_tag.replace('<li>', '<li style="padding-bottom: 10px;">')
            else:
                # Append to existing style
                modified_li = re.sub(
                    r'style="([^"]*)"',
                    r'style="\1; padding-bottom: 10px;"',
                    li_tag
                )
            list_content = list_content.replace(li_tag, modified_li, 1)

        return list_content

    html = re.sub(r'<ul>.*?</ul>', add_list_spacing, html, flags=re.DOTALL)
    html = re.sub(r'<ol>.*?</ol>', add_list_spacing, html, flags=re.DOTALL)

    # Replace placeholder with actual personalization token (after all other processing)
    html = html.replace('__PERSONALIZATION_TOKEN__', "{{ personalization_token('contact.firstname', 'Hey') }}")

    return html


def apply_brand_styles_to_html(html: str) -> str:
    """
    Apply brand guidelines styling directly to HTML content

    Args:
        html: The HTML content string

    Returns:
        HTML wrapped with inline styles and content formatting
    """
    if not brand_guidelines:
        return html

    # First apply content formatting patterns
    html = apply_iwt_content_formatting(html)

    typography = brand_guidelines.get("typography", {})
    colors = brand_guidelines.get("colors", {})
    spacing = brand_guidelines.get("spacing", {})

    # Build inline style string
    styles = []
    if typography.get("primaryFont"):
        styles.append(f"font-family: {typography['primaryFont']}")
    if typography.get("bodySize"):
        styles.append(f"font-size: {typography['bodySize']}px")
    if typography.get("bodyLineHeight"):
        styles.append(f"line-height: {typography['bodyLineHeight']}")
    if colors.get("text"):
        styles.append(f"color: {colors['text']}")
    if spacing.get("modulePaddingTop"):
        styles.append(f"padding-top: {spacing['modulePaddingTop']}")
    if spacing.get("modulePaddingBottom"):
        styles.append(f"padding-bottom: {spacing['modulePaddingBottom']}")

    style_attr = "; ".join(styles)

    # Wrap HTML in div with inline styles
    return f'<div style="{style_attr}">{html}</div>'


def apply_brand_styles_to_text_module(widget: Dict) -> Dict:
    """
    Apply brand guidelines to a rich text module

    Args:
        widget: The widget dictionary

    Returns:
        Updated widget with brand styles applied
    """
    if not brand_guidelines:
        return widget

    # Apply inline styles to the HTML content
    html_content = widget["body"].get("html", "")
    widget["body"]["html"] = apply_brand_styles_to_html(html_content)

    return widget


def apply_brand_styles_to_image_module(widget: Dict) -> Dict:
    """
    Apply brand guidelines to an image module (default HubSpot email image module)

    Args:
        widget: The widget dictionary

    Returns:
        Updated widget with brand styles applied
    """
    if not brand_guidelines:
        return widget

    images_config = brand_guidelines.get("images", {})
    spacing = brand_guidelines.get("spacing", {})

    # Apply image width
    if images_config.get("defaultWidth"):
        widget["body"]["img"]["width"] = images_config["defaultWidth"]

    # Apply corner radius through the style object
    if images_config.get("cornerRadius"):
        widget["body"]["style"]["corner_radius"] = images_config["cornerRadius"]
        widget["body"]["style"]["corner_radius_unit"] = "px"

    # Apply padding through hs_wrapper_css
    wrapper_css = {}
    if spacing.get("modulePaddingTop"):
        wrapper_css["padding-top"] = spacing["modulePaddingTop"]
    if spacing.get("modulePaddingBottom"):
        wrapper_css["padding-bottom"] = spacing["modulePaddingBottom"]

    # Add left/right padding if specified in images config
    if images_config.get("padding"):
        # Parse padding like "10px 20px"
        padding_parts = images_config["padding"].split()
        if len(padding_parts) == 2:
            wrapper_css["padding-left"] = padding_parts[1]
            wrapper_css["padding-right"] = padding_parts[1]

    if wrapper_css:
        widget["body"]["hs_wrapper_css"] = wrapper_css

    return widget


def get_section_styles() -> Dict:
    """
    Get section styles from brand guidelines

    Returns:
        Dictionary of section style properties
    """
    if not brand_guidelines:
        return {
            "paddingTop": "40px",
            "paddingBottom": "40px"
        }

    spacing = brand_guidelines.get("spacing", {})
    colors = brand_guidelines.get("colors", {})

    styles = {
        "paddingTop": spacing.get("sectionPaddingTop", "40px"),
        "paddingBottom": spacing.get("sectionPaddingBottom", "40px")
    }

    if colors.get("background"):
        styles["backgroundColor"] = colors["background"]

    return styles


def parse_markdown(file_path: str) -> Tuple[str, List[Tuple[str, bytes, str]]]:
    """
    Parse markdown file and extract HTML and images

    Returns:
        Tuple of (html_content, list of (alt_text, image_bytes, filename))
    """
    with open(file_path, 'r', encoding='utf-8') as f:
        md_content = f.read()

    # Convert markdown to HTML
    html = markdown.markdown(md_content)

    # Extract local image references
    images = []
    image_pattern = r'!\[(.*?)\]\((.*?)\)'
    matches = re.findall(image_pattern, md_content)

    base_path = Path(file_path).parent

    for alt_text, img_path in matches:
        # Skip URLs (already hosted)
        if img_path.startswith(('http://', 'https://')):
            continue

        # Handle local file
        full_path = base_path / img_path
        if full_path.exists():
            with open(full_path, 'rb') as img_file:
                img_bytes = img_file.read()
            filename = full_path.name
            images.append((alt_text, img_bytes, filename))
        else:
            logger.warning(f"Image not found: {full_path}")

    return html, images


def parse_docx_blocks(file_path: str) -> List[Tuple]:
    """
    Parse DOCX file and return content blocks in order

    Returns:
        List of tuples: ('text', html_content) or ('image', image_bytes, filename)
    """
    doc = Document(file_path)

    # Build a mapping of image relationship IDs to image data
    image_map = {}
    for rel in doc.part.rels.values():
        if "image" in rel.target_ref:
            try:
                image_part = rel.target_part
                image_bytes = image_part.blob
                content_type = image_part.content_type
                ext_map = {
                    'image/jpeg': 'jpg',
                    'image/png': 'png',
                    'image/gif': 'gif',
                    'image/bmp': 'bmp'
                }
                ext = ext_map.get(content_type, 'jpg')
                img_hash = hashlib.md5(image_bytes).hexdigest()[:8]
                image_map[rel.rId] = (image_bytes, ext, img_hash)
            except Exception as e:
                logger.warning(f"Failed to extract image: {e}")

    # Extract content blocks in order
    content_blocks = []
    image_index = 0
    text_buffer = []
    in_list = False
    list_items = []

    for element in doc.element.body:
        if element.tag.endswith('p'):
            para = None
            for p in doc.paragraphs:
                if p._element == element:
                    para = p
                    break

            if para:
                # Check if paragraph contains an image
                has_image = False
                for run in para.runs:
                    for drawing in run._element.findall('.//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}drawing'):
                        blip = drawing.find('.//{http://schemas.openxmlformats.org/drawingml/2006/main}blip')
                        if blip is not None:
                            embed_id = blip.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed')
                            if embed_id and embed_id in image_map:
                                # Flush any open list
                                if in_list and list_items:
                                    text_buffer.append("<ul>")
                                    for item in list_items:
                                        text_buffer.append(f"<li>{item}</li>")
                                    text_buffer.append("</ul>")
                                    list_items = []
                                    in_list = False

                                # Flush text buffer before image
                                if text_buffer:
                                    content_blocks.append(('text', "\n".join(text_buffer)))
                                    text_buffer = []

                                image_bytes, ext, img_hash = image_map[embed_id]
                                filename = f"image_{image_index}_{img_hash}.{ext}"
                                content_blocks.append(('image', image_bytes, filename))
                                image_index += 1
                                has_image = True

                # Add text to buffer
                if para.text.strip() and not has_image:
                    # Check if this is a list item
                    is_list_item = False
                    if para.style and para.style.name in ['List Paragraph', 'List Bullet', 'List Number']:
                        is_list_item = True
                    # Also check for numbering properties
                    elif para._element.find('.//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}numPr') is not None:
                        is_list_item = True

                    if is_list_item:
                        # This is a list item
                        if not in_list:
                            in_list = True
                        list_items.append(para.text)
                    else:
                        # Not a list item - flush any open list first
                        if in_list and list_items:
                            text_buffer.append("<ul>")
                            for item in list_items:
                                text_buffer.append(f"<li>{item}</li>")
                            text_buffer.append("</ul>")
                            list_items = []
                            in_list = False

                        # Add paragraph
                        if para.style.name.startswith('Heading'):
                            level = para.style.name.replace('Heading ', '')
                            try:
                                level = int(level)
                                text_buffer.append(f"<h{level}>{para.text}</h{level}>")
                            except ValueError:
                                text_buffer.append(f"<p>{para.text}</p>")
                        else:
                            text_buffer.append(f"<p>{para.text}</p>")

    # Flush any remaining list
    if in_list and list_items:
        text_buffer.append("<ul>")
        for item in list_items:
            text_buffer.append(f"<li>{item}</li>")
        text_buffer.append("</ul>")
        list_items = []

    # Flush remaining text
    if text_buffer:
        content_blocks.append(('text', "\n".join(text_buffer)))

    return content_blocks


def parse_docx(file_path: str) -> Tuple[str, List[Tuple[str, bytes, str]]]:
    """
    Parse DOCX file (backward compatibility wrapper)

    Returns:
        Tuple of (html_content, list of (alt_text, image_bytes, filename))
    """
    blocks = parse_docx_blocks(file_path)

    # Extract text and images separately for backward compatibility
    html_parts = [block[1] for block in blocks if block[0] == 'text']
    html = "\n".join(html_parts)

    images = [("Embedded image", block[1], block[2]) for block in blocks if block[0] == 'image']

    return html, images


def upload_image_to_hubspot(image_bytes: bytes, filename: str) -> Optional[str]:
    """
    Upload image to HubSpot File Manager

    Returns:
        CDN URL of uploaded image or None on failure
    """
    url = "https://api.hubapi.com/files/v3/files"

    # Prepare multipart form data
    files = {
        'file': (filename, BytesIO(image_bytes)),
    }

    data = {
        'folderPath': config['file_folder_path'],
        'options': json.dumps({
            "access": "PUBLIC_INDEXABLE",
            "overwrite": False
        })
    }

    headers = {
        "Authorization": f"Bearer {config['hubspot_api_key']}"
    }

    try:
        response = requests.post(url, headers=headers, files=files, data=data)
        response.raise_for_status()
        result = response.json()
        cdn_url = result.get('url')
        logger.info(f"Successfully uploaded image: {filename} -> {cdn_url}")
        return cdn_url
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to upload image {filename}: {e}")
        if hasattr(e.response, 'text'):
            logger.error(f"Response: {e.response.text}")
        return None


def create_hubspot_email_from_blocks(email_name: str, subject_line: str, content_blocks: List[Tuple], business_unit_id: Optional[str] = None) -> Dict:
    """
    Create a marketing email draft in HubSpot from content blocks

    This function creates an optimized email structure to prevent Gmail clipping:
    - Uses HubSpot's default modules (@hubspot/rich_text, @hubspot/email_linked_image)
    - Places all content modules in a SINGLE section to minimize HTML bloat
    - Only creates new sections when column layout changes (future enhancement)
    - Gmail clips emails over 102KB; each section adds significant HTML overhead

    Args:
        email_name: Name for the email
        subject_line: Email subject
        content_blocks: List of ('text', html) or ('image', cdn_url) tuples

    Returns:
        Dictionary with email_id, email_url, and status
    """
    url = "https://api.hubapi.com/marketing/v3/emails"
    headers = get_hubspot_headers()

    try:
        # Step 1: Create the email
        payload = {
            "name": email_name,
            "subject": subject_line,
            "emailType": "BATCH_EMAIL"
        }
        # Route the draft into a brand's Business Unit when configured (architecture decision #2).
        # NOTE: verify the exact field/placement for businessUnitId on POST /marketing/v3/emails
        # against the current HubSpot API before trusting multi-BU routing in production.
        if business_unit_id:
            payload["businessUnitId"] = business_unit_id

        logger.info(f"Creating email with name: {email_name}")
        response = requests.post(url, headers=headers, json=payload)
        response.raise_for_status()
        result = response.json()

        email_id = result.get('id')
        portal_id = result.get('portalId') or get_portal_id()

        logger.info(f"Email created with ID: {email_id}")

        # Step 2: Build sections and widgets from content blocks
        update_url = f"https://api.hubapi.com/marketing/v3/emails/{email_id}/draft"

        sections = []
        widgets = {}
        widget_index = 0

        # Create main content section with all content modules (single column)
        # IMPORTANT: All modules go in ONE section to prevent Gmail clipping
        # Multiple sections create HTML bloat that can push emails over 102KB limit
        main_section_widgets = []

        for block_type, block_data in content_blocks:
            widget_id = f"module-{widget_index}"
            main_section_widgets.append(widget_id)

            if block_type == 'text':
                # Create text module using HubSpot's default rich_text module
                widget = {
                    "id": widget_id,
                    "name": widget_id,
                    "type": "module",
                    "order": widget_index,
                    "body": {
                        "path": "@hubspot/rich_text",
                        "css_class": "dnd-module",
                        "html": block_data,
                        "schema_version": 2
                    },
                    "css": {},
                    "child_css": {},
                    "styles": {
                        "breakpointStyles": {
                            "default": {},
                            "mobile": {}
                        }
                    }
                }
                # Apply brand styles
                widget = apply_brand_styles_to_text_module(widget)
                widgets[widget_id] = widget

            elif block_type == 'image':
                # Create image module using HubSpot's default email image module (module_id: 1367093)
                # This is the same module that appears when you drag an image into the email editor
                widget = {
                    "id": widget_id,
                    "name": widget_id,
                    "type": "module",
                    "module_id": 1367093,
                    "order": widget_index,
                    "body": {
                        "hs_enable_module_padding": True,
                        "img": {
                            "src": block_data,
                            "alt": "Image",
                            "width": 600,
                            "height": 400
                        },
                        "style": {},
                        "hs_wrapper_css": {}
                    },
                    "css": {},
                    "child_css": {},
                    "styles": {}
                }
                # Apply brand styles
                widget = apply_brand_styles_to_image_module(widget)
                widgets[widget_id] = widget

            widget_index += 1

        # Add main content section with all modules
        # Apply brand styles to section
        section_styles = get_section_styles()
        sections.append({
            "id": "section-0",
            "columns": [{
                "id": "column-0-0",
                "width": 12,
                "widgets": main_section_widgets
            }],
            "style": section_styles
        })

        # Add footer section (separate section for footer)
        footer_widget_id = "module-footer"
        sections.append({
            "id": "section-1",
            "columns": [{
                "id": "column-1-0",
                "width": 12,
                "widgets": [footer_widget_id]
            }],
            "style": {
                "paddingTop": "0px",
                "paddingBottom": "0px"
            }
        })

        widgets[footer_widget_id] = {
            "id": footer_widget_id,
            "name": footer_widget_id,
            "type": "module",
            "order": 999,
            "body": {
                "path": "@hubspot/email_footer",
                "align": "center",
                "unsubscribe_link_type": "both",
                "schema_version": 2
            },
            "css": {},
            "child_css": {},
            "styles": {
                "breakpointStyles": {
                    "default": {},
                    "mobile": {}
                }
            }
        }

        # Build the complete payload
        update_payload = {
            "content": {
                "flexAreas": {
                    "main": {
                        "sections": sections
                    }
                },
                "widgets": widgets
            }
        }

        logger.info(f"Updating email content for ID: {email_id}")
        update_response = requests.patch(update_url, headers=headers, json=update_payload)

        logger.info(f"Update response status: {update_response.status_code}")
        if update_response.status_code != 200:
            logger.error(f"Update failed: {update_response.text[:500]}")
        else:
            logger.info(f"Email content updated successfully")

        update_response.raise_for_status()

        # Build email URL
        email_url = f"https://app.hubspot.com/email/{portal_id}/edit/{email_id}"

        return {
            "email_id": str(email_id),
            "email_url": email_url,
            "status": "draft"
        }
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to create/update email: {e}")
        if hasattr(e, 'response') and hasattr(e.response, 'text'):
            logger.error(f"Response: {e.response.text}")
        raise Exception(f"Failed to create HubSpot email: {str(e)}")


def create_hubspot_email(email_name: str, subject_line: str, html_body: str, image_map: Dict[str, str] = None) -> Dict:
    """
    Create a marketing email draft in HubSpot

    Args:
        email_name: Name for the email
        subject_line: Email subject
        html_body: HTML content
        image_map: Dictionary mapping filenames to CDN URLs

    Returns:
        Dictionary with email_id, email_url, and status
    """
    if image_map is None:
        image_map = {}
    url = "https://api.hubapi.com/marketing/v3/emails"

    headers = get_hubspot_headers()

    try:
        # Step 1: Create the email
        payload = {
            "name": email_name,
            "subject": subject_line,
            "emailType": "BATCH_EMAIL"
        }

        logger.info(f"Creating email with name: {email_name}")
        response = requests.post(url, headers=headers, json=payload)
        response.raise_for_status()
        result = response.json()

        email_id = result.get('id')
        portal_id = result.get('portalId') or get_portal_id()

        logger.info(f"Email created with ID: {email_id}, template: {result.get('content', {}).get('templatePath')}")

        # Step 2: Update the email content using the PATCH endpoint
        # HubSpot emails use flexAreas with sections, columns, and widgets
        update_url = f"https://api.hubapi.com/marketing/v3/emails/{email_id}/draft"

        # Build sections and widgets
        sections = [
            {
                "id": "section-0",
                "columns": [
                    {
                        "id": "column-0-0",
                        "width": 12,
                        "widgets": ["module-0-0-0"]
                    }
                ],
                "style": {
                    "paddingTop": "40px",
                    "paddingBottom": "40px"
                }
            }
        ]

        widgets = {
            "module-0-0-0": {
                "id": "module-0-0-0",
                "name": "module-0-0-0",
                "type": "module",
                "module_id": 1155639,
                "order": 2,
                "body": {
                    "path": "@hubspot/rich_text",
                    "css_class": "dnd-module",
                    "html": html_body,
                    "schema_version": 2
                },
                "css": {},
                "child_css": {},
                "styles": {
                    "breakpointStyles": {
                        "default": {},
                        "mobile": {}
                    }
                }
            }
        }

        # Add image modules for each uploaded image
        image_section_index = 1
        for idx, (filename, cdn_url) in enumerate(image_map.items()):
            section_id = f"section-{image_section_index}"
            column_id = f"column-{image_section_index}-0"
            widget_id = f"module-image-{idx}"

            sections.append({
                "id": section_id,
                "columns": [
                    {
                        "id": column_id,
                        "width": 12,
                        "widgets": [widget_id]
                    }
                ],
                "style": {
                    "paddingTop": "20px",
                    "paddingBottom": "20px"
                }
            })

            widgets[widget_id] = {
                "id": widget_id,
                "name": widget_id,
                "type": "module",
                "order": 100 + idx,
                "body": {
                    "path": "@hubspot/email_linked_image",
                    "css_class": "dnd-module",
                    "img": {
                        "src": cdn_url,
                        "alt": "Image",
                        "loading": "disabled",
                        "width": 600,
                        "height": 400
                    },
                    "link": "",
                    "target": False,
                    "schema_version": 2
                },
                "css": {},
                "child_css": {},
                "styles": {
                    "breakpointStyles": {
                        "default": {},
                        "mobile": {}
                    }
                }
            }

            image_section_index += 1

        # Add footer section
        sections.append({
            "id": f"section-{image_section_index}",
            "columns": [
                {
                    "id": f"column-{image_section_index}-0",
                    "width": 12,
                    "widgets": ["module-footer"]
                }
            ],
            "style": {
                "paddingTop": "0px",
                "paddingBottom": "0px"
            }
        })

        widgets["module-footer"] = {
            "id": "module-footer",
            "name": "module-footer",
            "type": "module",
            "module_id": 2869621,
            "order": 999,
            "body": {
                "path": "@hubspot/email_footer",
                "align": "center",
                "unsubscribe_link_type": "both",
                "schema_version": 2
            },
            "css": {},
            "child_css": {},
            "styles": {
                "breakpointStyles": {
                    "default": {},
                    "mobile": {}
                }
            }
        }

        # Build the complete payload
        update_payload = {
            "content": {
                "flexAreas": {
                    "main": {
                        "sections": sections
                    }
                },
                "widgets": widgets
            }
        }

        logger.info(f"Updating email content for ID: {email_id}")

        update_response = requests.patch(update_url, headers=headers, json=update_payload)

        # Log the response even if it fails
        logger.info(f"Update response status: {update_response.status_code}")
        if update_response.status_code != 200:
            logger.error(f"Update failed: {update_response.text[:500]}")
        else:
            logger.info(f"Email content updated successfully")

        update_response.raise_for_status()

        # Build email URL
        email_url = f"https://app.hubspot.com/email/{portal_id}/edit/{email_id}"

        return {
            "email_id": str(email_id),
            "email_url": email_url,
            "status": "draft"
        }
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to create/update email: {e}")
        if hasattr(e, 'response') and hasattr(e.response, 'text'):
            logger.error(f"Response: {e.response.text}")
        raise Exception(f"Failed to create HubSpot email: {str(e)}")


def replace_images_in_html(html: str, image_map: Dict[str, str]) -> str:
    """
    Replace local image references with HubSpot CDN URLs

    Args:
        html: HTML content
        image_map: Dictionary mapping original filenames to CDN URLs
    """
    # Add images at the end with proper styling
    if image_map:
        html += "\n<div style='margin-top: 20px;'>\n"
        for filename, cdn_url in image_map.items():
            html += f"<p style='text-align: center; margin: 10px 0;'><img src='{cdn_url}' alt='Image' style='max-width: 100%; height: auto;' /></p>\n"
        html += "</div>\n"

    return html


# ---------------------------------------------------------------------------
# Inline-Markdown → ordered blocks (text / image / button) and the native-module
# email-content builder. Reference shapes verified live (de-risk test 2026-06-02):
#   custom module  → body.path = "<design-manager path>" + field values
#   image          → body.path = "@hubspot/image_email" + body.img
# ---------------------------------------------------------------------------

# Button authored on its own line:  [[button: Label | https://url]]
_BUTTON_RE = re.compile(r'^\s*\[\[\s*button\s*:\s*(?P<text>.+?)\s*\|\s*(?P<url>\S+?)\s*\]\]\s*$',
                        re.IGNORECASE)
# Standalone hosted-image line:  ![alt](https://...)
_IMAGE_RE = re.compile(r'^\s*!\[(?P<alt>[^\]]*)\]\((?P<url>https?://[^)\s]+)\)\s*$')
# Standalone inline base64 data-URI image line:  ![alt](data:image/png;base64,iVBOR...)
# Lets Claude.ai attach generated images / pasted screenshots directly; uploaded to
# HubSpot in create_email_draft AFTER parsing (the parser stays network-free).
_DATA_IMAGE_RE = re.compile(
    r'^\s*!\[(?P<alt>[^\]]*)\]\(\s*(?P<uri>data:image/[^;,\s]+;base64,[A-Za-z0-9+/=\s]+?)\s*\)\s*$'
)

# Map an image MIME type to a sensible file extension for the HubSpot upload filename.
_DATA_IMAGE_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
    "image/bmp": "bmp",
}

# A drafter writes the literal token NAME (uppercase) for the recipient's first name;
# it becomes a HubSpot personalization token with a safe fallback. Rendered inside rich_text.
_PERSONALIZATION_TOKEN = "{{ personalization_token('contact.firstname', 'there') }}"


def _apply_personalization(html: str) -> str:
    """Replace the standalone uppercase placeholder NAME with a first-name personalization token."""
    return re.sub(r'\bNAME\b', _PERSONALIZATION_TOKEN, html)


def parse_inline_markdown_to_blocks(body_markdown: str) -> List[Tuple]:
    """
    Split inline Markdown into ordered content blocks for native-module emission:
      ('text', html)              -> @hubspot/rich_text
      ('image', {'src','alt'})    -> @hubspot/image_email
      ('button', {'text','url'})  -> custom button module

    Standalone-line images and [[button: ...]] markers become their own native modules;
    everything else accumulates and renders to HTML as rich-text blocks. Two image forms
    are recognised on their own line: a hosted `https://` URL (used as-is) and an inline
    base64 data URI `data:image/...;base64,...` (kept verbatim in `src` here — the actual
    HubSpot upload happens in create_email_draft so this parser stays network-free).
    Other non-https images are left inside the text (remote mode cannot host local files).
    """
    blocks: List[Tuple] = []
    text_buf: List[str] = []

    def flush_text():
        if text_buf:
            md = "\n".join(text_buf).strip()
            if md:
                blocks.append(('text', _apply_personalization(markdown.markdown(md))))
            text_buf.clear()

    for line in body_markdown.splitlines():
        mbtn = _BUTTON_RE.match(line)
        mdata = _DATA_IMAGE_RE.match(line)
        mimg = _IMAGE_RE.match(line)
        if mbtn:
            flush_text()
            blocks.append(('button', {'text': mbtn.group('text'), 'url': mbtn.group('url')}))
        elif mdata:
            # Inline base64 image. Strip internal whitespace the renderer may have wrapped in;
            # the data URI is decoded + uploaded later in create_email_draft.
            flush_text()
            uri = re.sub(r'\s+', '', mdata.group('uri'))
            blocks.append(('image', {'src': uri, 'alt': mdata.group('alt') or 'Image'}))
        elif mimg:
            flush_text()
            blocks.append(('image', {'src': mimg.group('url'), 'alt': mimg.group('alt') or 'Image'}))
        else:
            text_buf.append(line)
    flush_text()
    if not blocks:
        blocks.append(('text', _apply_personalization(markdown.markdown(body_markdown))))
    return blocks


_DATA_URI_RE = re.compile(r'^data:(?P<ct>image/[^;,\s]+);base64,(?P<b64>.+)$', re.DOTALL)


def resolve_data_uri_images(blocks: List[Tuple]) -> List[Tuple]:
    """
    Upload any inline base64 data-URI image blocks to HubSpot and swap in the CDN URL.

    Iterates the ordered blocks from parse_inline_markdown_to_blocks. For each image block
    whose `src` is a `data:image/...;base64,...` URI, decode the base64, derive a filename
    (content-type extension + a short content hash) and upload via upload_image_to_hubspot.
    On success the block's `src` is replaced with the returned CDN URL; on failure (bad
    base64, unsupported type, or a None upload result) the image block is DROPPED with a
    warning so a `data:` URI never reaches HubSpot and the draft still succeeds.

    https:// image blocks and all non-image blocks pass through unchanged. This is the only
    network-touching step in the inline pipeline; the parser itself stays pure.
    """
    resolved: List[Tuple] = []
    for block in blocks:
        if block[0] != 'image':
            resolved.append(block)
            continue

        data = block[1]
        src = data.get('src', '')
        if not src.startswith('data:'):
            resolved.append(block)  # already-hosted https URL — pass through untouched
            continue

        m = _DATA_URI_RE.match(src)
        if not m:
            logger.warning("Dropping inline image: malformed data URI (not base64 image/*).")
            continue
        content_type = m.group('ct').lower()
        try:
            image_bytes = base64.b64decode(m.group('b64'), validate=True)
        except Exception as e:
            logger.warning(f"Dropping inline image: base64 decode failed ({e}).")
            continue
        if not image_bytes:
            logger.warning("Dropping inline image: decoded to zero bytes.")
            continue

        ext = _DATA_IMAGE_EXT.get(content_type, 'png')
        img_hash = hashlib.md5(image_bytes).hexdigest()[:8]
        filename = f"inline_{img_hash}.{ext}"

        cdn_url = upload_image_to_hubspot(image_bytes, filename)
        if not cdn_url:
            logger.warning(f"Dropping inline image {filename}: HubSpot upload returned no URL.")
            continue

        logger.info(f"Inline image uploaded: {filename} ({len(image_bytes)} bytes) -> {cdn_url}")
        resolved.append(('image', {'src': cdn_url, 'alt': data.get('alt', 'Image')}))
    return resolved


def build_native_email_content(email_name: str, subject_line: str, blocks: List[Tuple],
                               business_unit_id: Optional[str] = None,
                               office_location_id: Optional[str] = None,
                               button_color: Optional[str] = None,
                               footer_html: Optional[str] = None,
                               footer_bg: Optional[str] = None) -> Dict:
    """
    Create a marketing-email draft using the SAME native modules Edanz's production emails use:
      text   → @hubspot/rich_text
      image  → @hubspot/image_email
      button → native button module 1976948, styled with the brand colour (button_color)
      footer → @hubspot/email_footer; when footer_html is given, display=custom with branded
               HTML in a dark (footer_bg) section; otherwise the default account CAN-SPAM footer.
    Content lives in one section (Gmail 102KB-clip avoidance); the footer is its own section.
    Returns {email_id, email_url, status}.
    """
    headers = get_hubspot_headers()

    payload = {"name": email_name, "subject": subject_line, "emailType": "BATCH_EMAIL"}
    if business_unit_id:
        payload["businessUnitId"] = business_unit_id
    if office_location_id:
        payload["subscriptionDetails"] = {"officeLocationId": office_location_id}
    r = requests.post("https://api.hubapi.com/marketing/v3/emails", headers=headers, json=payload)
    r.raise_for_status()
    result = r.json()
    email_id = result.get("id")
    portal_id = result.get("portalId") or get_portal_id()

    btn_color = button_color or "#0B5394"

    # Content widgets (text / image / button) — one section.
    widgets: Dict[str, Dict] = {}
    content_ids: List[str] = []
    for i, (kind, data) in enumerate(blocks):
        wid = f"module-{i}"
        widget = {"id": wid, "name": wid, "type": "module", "order": i,
                  "css": {}, "child_css": {}, "styles": {}}
        if kind == 'text':
            widget["body"] = {"path": "@hubspot/rich_text", "css_class": "dnd-module",
                              "html": data, "schema_version": 2}
        elif kind == 'image':
            widget["body"] = {"path": "@hubspot/image_email",
                              "img": {"src": data["src"], "alt": data.get("alt", "Image")},
                              "schema_version": 2}
        elif kind == 'button':
            # HubSpot's native email button module (the same one Edanz production emails use),
            # styled with the brand colour. Referenced by module_id, no path.
            widget["module_id"] = 1976948
            widget["body"] = {"module_id": 1976948, "text": data["text"], "destination": data["url"],
                              "font_color": "#ffffff", "corner_radius": 6,
                              "style": {"background_color": {"color": btn_color, "opacity": 100}},
                              "schema_version": 2}
        else:
            continue
        content_ids.append(wid)
        widgets[wid] = widget

    # Footer: branded custom HTML in a dark section when provided, else the default footer.
    if footer_html:
        widgets["module-footer"] = {
            "id": "module-footer", "name": "module-footer", "type": "module", "order": 999,
            "body": {"path": "@hubspot/email_footer", "display": "custom", "footer_html": footer_html,
                     "align": "center", "unsubscribe_link_type": "both",
                     "font": {"color": "#ffffff", "font": "Arial, sans-serif",
                              "size": {"units": "px", "value": 12}},
                     "schema_version": 2},
            "css": {}, "child_css": {}, "styles": {}}
        footer_style = {"backgroundColor": footer_bg or "#333333", "paddingTop": "24px", "paddingBottom": "24px"}
    else:
        widgets["module-footer"] = {
            "id": "module-footer", "name": "module-footer", "type": "module", "order": 999,
            "body": {"path": "@hubspot/email_footer", "align": "center",
                     "unsubscribe_link_type": "both", "schema_version": 2},
            "css": {}, "child_css": {}, "styles": {}}
        footer_style = {"paddingTop": "0px", "paddingBottom": "0px"}

    sections = [
        {"id": "section-content",
         "columns": [{"id": "col-content", "width": 12, "widgets": content_ids}],
         "style": {"paddingTop": "20px", "paddingBottom": "20px"}},
        {"id": "section-footer",
         "columns": [{"id": "col-footer", "width": 12, "widgets": ["module-footer"]}],
         "style": footer_style},
    ]

    patch = requests.patch(
        f"https://api.hubapi.com/marketing/v3/emails/{email_id}/draft",
        headers=headers,
        json={"content": {"flexAreas": {"main": {"sections": sections}}, "widgets": widgets}},
    )
    if patch.status_code != 200:
        logger.error(f"Draft content update failed: {patch.text[:500]}")
    patch.raise_for_status()

    return {"email_id": str(email_id),
            "email_url": f"https://app.hubspot.com/email/{portal_id}/edit/{email_id}",
            "status": "draft"}


@mcp.tool()
def create_email_draft(
    subject: str,
    body_markdown: str,
    brand: Optional[str] = None,
    email_name: Optional[str] = None,
    preheader: Optional[str] = None,
) -> Dict:
    """
    Create a HubSpot marketing email DRAFT from inline Markdown content.

    This is the remote / Claude.ai-web entry point: content is passed directly as a string
    (no local-file access, unlike create_marketing_email). Sending is never exposed — the
    result is always a draft for human review in HubSpot.

    Args:
        subject: Email subject line.
        body_markdown: Email body as Markdown, rendered into NATIVE HubSpot modules:
            text → rich_text; a standalone image line → @hubspot/image_email;
            a standalone `[[button: Label | https://url]]` line → the branded button module.
            Images on their own line may be EITHER an already-hosted `![alt](https://…)` URL
            (used as-is) OR an inline base64 data URI `![alt](data:image/png;base64,…)` — the
            latter (e.g. a generated image or pasted screenshot) is uploaded to HubSpot
            automatically and its CDN URL substituted. Local file paths are not supported in
            remote mode; an inline image that fails to upload is dropped from the draft.
        brand: Optional brand key (e.g. 'edanz') mapped to a HubSpot Business Unit via
            config['brands']. Omit for the default / single-BU portal.
        email_name: Optional internal name shown in the HubSpot dashboard. Defaults to subject.
        preheader: Optional preview text. NOT YET WIRED to the API (see TODO) — accepted now
            for a forward-compatible signature and recorded in the audit log.

    Returns:
        Dict with email_id, email_url, status ('draft'), and brand.
    """
    brand_cfg = (config.get("brands", {}).get(brand) or {}) if brand else {}
    business_unit_id = resolve_business_unit(brand)
    office_location_id = brand_cfg.get("office_location_id")
    button_color = brand_cfg.get("button_color")
    footer_html = brand_cfg.get("footer_html")
    footer_bg = brand_cfg.get("footer_bg")
    name = email_name or subject

    # Parse into ordered native-module blocks (text / image / button).
    blocks = parse_inline_markdown_to_blocks(body_markdown)
    # Upload any inline base64 data-URI images to HubSpot and swap in their CDN URLs
    # (https:// images pass through). Done AFTER parsing, BEFORE building content, so the
    # parser stays network-free. Failed uploads are dropped, not emitted as data: URIs.
    blocks = resolve_data_uri_images(blocks)
    counts: Dict[str, int] = {}
    for _kind, _ in blocks:
        counts[_kind] = counts.get(_kind, 0) + 1

    logger.info(f"Creating draft: name={name!r} brand={brand!r} bu={business_unit_id!r} blocks={counts}")
    try:
        result = build_native_email_content(name, subject, blocks, business_unit_id=business_unit_id,
                                            office_location_id=office_location_id, button_color=button_color,
                                            footer_html=footer_html, footer_bg=footer_bg)
    except Exception as e:
        audit_log({"event": "create_email_draft", "status": "error", "brand": brand,
                   "email_name": name, "subject": subject, "error": str(e)})
        raise

    result["brand"] = brand
    # TODO(preheader): set preview text once the correct HubSpot email field is confirmed.
    audit_log({
        "event": "create_email_draft",
        "status": result.get("status", "unknown"),
        "brand": brand,
        "business_unit_id": business_unit_id,
        "email_id": result.get("email_id"),
        "email_name": name,
        "subject": subject,
        "blocks": counts,
        "preheader": preheader,
    })
    logger.info(f"Draft created: {result.get('email_url')}")
    return result


@mcp.tool()
def create_marketing_email(doc_path: str, email_name: str, subject_line: str) -> Dict:
    """
    Create a HubSpot marketing email draft from a document file

    Args:
        doc_path: Absolute or relative path to document file (.md or .docx)
        email_name: Name for the email in HubSpot dashboard
        subject_line: Email subject line

    Returns:
        Dictionary with email_id, email_url, status, and images_uploaded count
    """
    # Convert to absolute path and validate file exists
    doc_path = os.path.abspath(os.path.expanduser(doc_path))
    logger.info(f"Attempting to read document: {doc_path}")
    logger.info(f"Current working directory: {os.getcwd()}")

    if not os.path.exists(doc_path):
        # Try to provide helpful error message with current directory
        cwd = os.getcwd()
        # List files in current directory for debugging
        try:
            files = os.listdir(cwd)
            logger.error(f"Files in {cwd}: {files}")
        except Exception as e:
            logger.error(f"Could not list directory: {e}")
        raise FileNotFoundError(f"Document not found: {doc_path}\nCurrent directory: {cwd}\nPlease provide an absolute path to the file on your local machine.")

    # Determine file type and parse
    file_ext = Path(doc_path).suffix.lower()

    if file_ext == '.md':
        logger.info(f"Parsing markdown file: {doc_path}")
        html, images = parse_markdown(doc_path)
        content_blocks = [('text', html)] + [('image', img[1], img[2]) for img in images]
    elif file_ext == '.docx':
        logger.info(f"Parsing DOCX file: {doc_path}")
        content_blocks = parse_docx_blocks(doc_path)
    else:
        raise ValueError(f"Unsupported file format: {file_ext}. Only .md and .docx are supported.")

    # Upload images and create content blocks with CDN URLs
    processed_blocks = []
    images_uploaded = 0

    for block in content_blocks:
        if block[0] == 'text':
            processed_blocks.append(('text', block[1]))
        elif block[0] == 'image':
            image_bytes, filename = block[1], block[2]
            cdn_url = upload_image_to_hubspot(image_bytes, filename)
            if cdn_url:
                processed_blocks.append(('image', cdn_url))
                images_uploaded += 1

    # Create email in HubSpot with interleaved content blocks
    logger.info(f"Creating HubSpot email: {email_name}")
    result = create_hubspot_email_from_blocks(email_name, subject_line, processed_blocks)

    # Add images_uploaded to result
    result['images_uploaded'] = images_uploaded

    logger.info(f"Successfully created email: {result['email_url']}")
    return result


# ---------------------------------------------------------------------------
# READ-ONLY review tools. These let Claude fetch and critique existing emails
# (drafts + sent) across the WHOLE portal, including emails authored by other
# people and in any Business Unit. They never create, update, or delete.
#
# Token efficiency is the governing constraint: the raw HubSpot email payload
# embeds full content/widgets/styleSettings (tens of KB per email). list_emails
# strips every email down to lightweight metadata; get_email extracts the body
# into readable ordered content (text/images/buttons) rather than dumping the
# raw module tree. Reference shapes verified live (2026-06-18):
#   list/get → top-level state, type, createdById, publishedById/Name,
#              primaryEmailCampaignId, businessUnitId, createdAt, updatedAt
#   content  → content.flexAreas.main + content.widgets{} (a dict keyed by
#              widget id; document order comes from each widget's `order` field)
#   widgets  → rich_text  body.html
#              image       body.img {src, alt}        (module_id 1367093 / @hubspot/image_email)
#              button       body.text + body.link_to  (module_id 1976948)
#              preview text body.value                (id "preview_text")
#   stats    → GET /marketing/v3/emails/{id}?includeStats=true → top-level `stats`
#              {counters{...}, ratios{...}, deviceBreakdown{...}}
# ---------------------------------------------------------------------------

_EMAILS_BASE = "https://api.hubapi.com/marketing/v3/emails"

# Lightweight metadata fields kept by list_emails. Everything else (notably
# content/widgets/styleSettings) is dropped so the model never sees the heavy tree.
_LIGHT_EMAIL_FIELDS = (
    "id", "name", "subject", "state", "type", "createdAt", "updatedAt",
    "publishedAt", "createdById", "updatedById", "publishedById",
    "publishedByName", "primaryEmailCampaignId", "businessUnitId",
    "isPublished", "archived",
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\f\v]+")


def _html_to_text(html: str) -> str:
    """Collapse rich_text HTML to legible plain text, preserving link URLs and structure.

    Keeps anchor targets inline as `text (url)`, turns <br>/<p>/<li>/<h*> boundaries into
    line breaks, strips the remaining tags, unescapes entities, and trims runaway whitespace.
    This is for human review, not round-tripping, so it errs toward readability.
    """
    if not html:
        return ""
    import html as _htmllib

    s = html
    # Surface anchor URLs: <a href="X">label</a> -> label (X)
    s = re.sub(
        r'<a\b[^>]*?href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        lambda m: f"{_TAG_RE.sub('', m.group(2)).strip()} ({m.group(1)})",
        s,
        flags=re.IGNORECASE | re.DOTALL,
    )
    # Block/line boundaries -> newlines.
    s = re.sub(r"<\s*br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"</\s*(p|div|li|tr|h[1-6]|ul|ol|table)\s*>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<\s*li\b[^>]*>", "- ", s, flags=re.IGNORECASE)
    s = _TAG_RE.sub("", s)
    s = _htmllib.unescape(s)
    s = _WS_RE.sub(" ", s)
    # Collapse 3+ blank lines, trim each line.
    lines = [ln.strip() for ln in s.splitlines()]
    out: List[str] = []
    blank = 0
    for ln in lines:
        if ln:
            out.append(ln)
            blank = 0
        else:
            blank += 1
            if blank <= 1:
                out.append("")
    return "\n".join(out).strip()


def _strip_to_light(email: Dict) -> Dict:
    """Project a raw email object down to the lightweight metadata fields only."""
    light = {k: email.get(k) for k in _LIGHT_EMAIL_FIELDS if email.get(k) is not None}
    # Author convenience: prefer a human name, fall back to the numeric id.
    light["author"] = email.get("publishedByName") or email.get("createdById")
    return light


def _extract_readable_content(content: Dict) -> Dict:
    """Pull the readable body out of an email `content` object in document order.

    Walks content.widgets{} ordered by each widget's `order` field (the section/column
    widget id lists are unreliable legacy refs, so we order by `order`). For each widget
    we emit a compact block: rich_text -> {type:text, text}; image -> {type:image, src, alt};
    button -> {type:button, text, url}; preview text is hoisted to `preheader`. The footer
    and unrecognised modules are summarised, not dumped. Returns {preheader, blocks}.
    """
    widgets = (content or {}).get("widgets", {}) or {}
    preheader = ""
    items: List[Tuple] = []  # (order, block)
    for wid, w in widgets.items():
        body = w.get("body", {}) or {}
        order = w.get("order")
        if order is None:
            order = body.get("order", 9999)
        path = body.get("path") or ""
        module_id = body.get("module_id") or w.get("module_id")

        if wid == "preview_text" or "value" in body and path == "" and module_id is None:
            preheader = (body.get("value") or "").strip() or preheader
            continue
        if path == "@hubspot/email_footer" or "footer" in str(wid).lower():
            items.append((order, {"type": "footer", "note": "standard unsubscribe / CAN-SPAM footer"}))
            continue
        if "html" in body:
            text = _html_to_text(body.get("html", ""))
            if text:
                items.append((order, {"type": "text", "text": text}))
            continue
        if "img" in body and isinstance(body["img"], dict):
            img = body["img"]
            items.append((order, {"type": "image", "src": img.get("src", ""), "alt": img.get("alt", "")}))
            continue
        if module_id == 1976948 or ("text" in body and "link_to" in body):
            # Native button module. `link_to` is often the literal field token "url"; the
            # actual destination lives in body['url'] when set. Surface whichever looks like a URL.
            url = body.get("url") or body.get("destination") or ""
            link_to = body.get("link_to")
            if isinstance(link_to, str) and link_to.startswith("http"):
                url = link_to
            items.append((order, {"type": "button", "text": body.get("text", ""), "url": url}))
            continue
        # Unknown module: note it without dumping the raw tree.
        items.append((order, {"type": "module", "note": path or (str(module_id) if module_id else "unknown")}))

    items.sort(key=lambda t: (t[0] if isinstance(t[0], (int, float)) else 9999))
    return {"preheader": preheader, "blocks": [b for _, b in items]}


@mcp.tool()
def list_emails(
    limit: int = 20,
    state: Optional[str] = None,
    brand: Optional[str] = None,
    search: Optional[str] = None,
    after: Optional[str] = None,
) -> Dict:
    """
    READ-ONLY. List existing HubSpot marketing emails as lightweight metadata.

    Spans the WHOLE Edanz portal across ALL authors and ALL Business Units (brands), including
    drafts and sent emails authored by other people. Returns only compact metadata per email
    (id, name, subject, state, type, dates, author, campaign id, businessUnitId) — the heavy
    content / widgets / styleSettings are stripped, so this is safe to call on large result sets.
    Use get_email(id) to read one email's actual body.

    Args:
        limit: Max emails to return (default 20, capped at 100).
        state: Optional case-insensitive state filter, e.g. DRAFT, PUBLISHED, AUTOMATED
            (the HubSpot list API has no state query param, so this is applied client-side).
        brand: Optional brand key (e.g. 'edanz') mapped to a Business Unit via config['brands'];
            only emails in that Business Unit are returned.
        search: Optional case-insensitive substring matched client-side against name and subject.
        after: Optional pagination cursor from a previous call's `next_after`.

    Returns:
        Dict {total, count, emails: [lightweight metadata...], next_after}. `next_after` is the
        cursor for the next page (None when exhausted). Note: client-side filters (state/brand/
        search) are applied to each fetched page, so a filtered page may return fewer than `limit`
        rows; follow `next_after` to continue.
    """
    limit = max(1, min(int(limit), 100))
    bu_id = resolve_business_unit(brand) if brand else None
    state_norm = state.strip().upper() if state else None
    search_norm = search.strip().lower() if search else None

    params: Dict[str, object] = {"limit": limit}
    if after:
        params["after"] = after

    r = requests.get(_EMAILS_BASE, headers=get_hubspot_headers(), params=params, timeout=30)
    r.raise_for_status()
    data = r.json()

    rows: List[Dict] = []
    for e in data.get("results", []):
        if state_norm and (e.get("state") or "").upper() != state_norm:
            continue
        if bu_id and str(e.get("businessUnitId") or "") != str(bu_id):
            continue
        if search_norm:
            hay = f"{e.get('name','')} {e.get('subject','')}".lower()
            if search_norm not in hay:
                continue
        rows.append(_strip_to_light(e))

    next_after = (data.get("paging", {}) or {}).get("next", {}).get("after")
    return {
        "total": data.get("total"),
        "count": len(rows),
        "emails": rows,
        "next_after": next_after,
    }


@mcp.tool()
def get_email(email_id: str, raw: bool = False) -> Dict:
    """
    READ-ONLY. Fetch ONE existing HubSpot marketing email. Works for any email in the
    portal regardless of author or Business Unit.

    Default (raw=False) — use this for normal copy / content review. Returns metadata
    (name, subject, preheader, state, type, author, dates, businessUnitId, campaign id) plus the
    body extracted into ordered, human-readable blocks — rich-text rendered to plain text (links
    preserved as `label (url)`), images as {src, alt}, buttons as {text, url} — rather than the
    raw widget JSON. This is the compact, token-efficient view.

    raw=True — opt-in structural source for CLONING, REVERSE-ENGINEERING, or AUDITING a
    template's layout. Returns the metadata header plus the full raw structural payload:
    `flexAreas` (the section/column/widget grid), `widgets` (raw widget definitions including
    their HTML bodies), `styleSettings`, and `templatePath` (+ template mode when present).
    This is the complete layout source you need to rebuild an email faithfully. It is MUCH
    larger than the default (tens of KB), so only request it when you actually need the
    structure, not for reading copy.

    Either way, for a DRAFT the latest in-progress buffer is read from the /draft endpoint;
    for any other state the published/base content is used, so raw reflects the same source
    as the readable view.

    Args:
        email_id: The HubSpot email id (from list_emails).
        raw: When True, return the full structural source (HTML, styleSettings, grid, template
            path) for cloning / reverse-engineering / auditing a layout instead of the readable
            blocks. Default False (compact readable view). Read-only either way.

    Returns:
        raw=False: Dict with metadata fields plus `content` = {preheader, blocks: [...]}.
        raw=True: Dict with metadata fields plus `content` = {flexAreas, widgets, styleSettings,
            templatePath, templateMode?, emailTemplateMode?}.
    """
    headers = get_hubspot_headers()
    base = requests.get(f"{_EMAILS_BASE}/{email_id}", headers=headers, timeout=30)
    base.raise_for_status()
    email = base.json()

    content = email.get("content", {}) or {}
    # For drafts, the live buffer lives at /draft; the base object returns published content.
    if (email.get("state") or "").upper() == "DRAFT":
        try:
            d = requests.get(f"{_EMAILS_BASE}/{email_id}/draft", headers=headers, timeout=30)
            if d.status_code == 200:
                dc = d.json().get("content")
                if dc:
                    content = dc
        except requests.exceptions.RequestException as exc:
            logger.warning(f"get_email: draft fetch failed for {email_id}, using base content: {exc}")

    result = _strip_to_light(email)
    if raw:
        # Full structural view: the grid, raw widget defs (incl. HTML bodies), styles, and
        # template path needed to clone / reverse-engineer the layout. Deliberately heavy.
        structural: Dict = {
            "flexAreas": content.get("flexAreas", {}) or {},
            "widgets": content.get("widgets", {}) or {},
            "styleSettings": content.get("styleSettings", {}) or {},
            "templatePath": content.get("templatePath"),
        }
        for k in ("templateMode", "emailTemplateMode"):
            if content.get(k) is not None:
                structural[k] = content.get(k)
        result["content"] = structural
    else:
        result["content"] = _extract_readable_content(content)
    return result


@mcp.tool()
def get_email_stats(email_id: str) -> Dict:
    """
    READ-ONLY. Performance statistics for a SENT marketing email.

    Spans the whole portal (any author / Business Unit). Reads HubSpot's own per-email stats via
    GET /marketing/v3/emails/{id}?includeStats=true (the same numbers shown on the email's
    Performance page). Returns the headline counters (sent, delivered, open, click, bounce,
    unsubscribed, spamreport, etc.), the computed ratios (open rate, click-through rate, etc.),
    and the device breakdown. For a DRAFT or never-sent email the counters will be zero / empty.

    Args:
        email_id: The HubSpot email id (from list_emails).

    Returns:
        Dict {id, name, subject, state, stats: {counters, ratios, deviceBreakdown}}.
    """
    r = requests.get(
        f"{_EMAILS_BASE}/{email_id}",
        headers=get_hubspot_headers(),
        params={"includeStats": "true"},
        timeout=30,
    )
    r.raise_for_status()
    email = r.json()
    stats = email.get("stats", {}) or {}
    return {
        "id": email.get("id"),
        "name": email.get("name"),
        "subject": email.get("subject"),
        "state": email.get("state"),
        "stats": {
            "counters": stats.get("counters", {}),
            "ratios": stats.get("ratios", {}),
            "deviceBreakdown": stats.get("deviceBreakdown", {}),
        },
    }


# --------------------------------------------------------------------------------------
# Phase 2: clone-and-fill template tooling.
#
# A curated template email is cloned (POST .../clone, which preserves widget ids) and its
# content-bearing widgets are filled from a slot manifest, leaving all brand furniture
# intact. Writes hit the DRAFT buffer ONLY (PATCH .../{id}/draft); nothing is published or
# sent. Architecture is settled and proven live (see PHASE2-CLONE-AND-FILL doc, Appendix A).
# --------------------------------------------------------------------------------------

# Widget body `path` -> slot kind. Only these three widget kinds are fillable.
_EDITABLE_WIDGET_KINDS = {
    "@hubspot/rich_text": "text",
    "@hubspot/button_email": "button",
    "@hubspot/image_email": "image",
}


def _infer_widget_kind(body: Dict) -> Optional[str]:
    """Infer a fillable widget's slot kind from its body.

    Primary signal is the widget `path` (@hubspot/rich_text|button_email|image_email).
    Some templates (e.g. the Capability primary-CTA buttons) carry no `path`: their body
    has the button shape (`text` + `destination`) directly. Treat that as a button too so
    the manifest walker does not miss path-less CTAs.

    Returns the slot kind ('text' | 'button' | 'image') or None if the widget is not fillable.
    """
    body = body or {}
    kind = _EDITABLE_WIDGET_KINDS.get(body.get("path"))
    if kind:
        return kind
    # Path-less button: a body that carries both the label and the link is a button.
    if body.get("text") is not None and body.get("destination") is not None:
        return "button"
    return None

# Manifests live in the repo, versioned with the server, one JSON file per template.
# Resolution is layout-robust: an explicit env override wins; otherwise we probe the
# repo-root `templates/` relative to the package (local/editable dev layout) and the
# current working directory (the Railway image runs from /app where the Dockerfile copies
# templates/ to /app/templates). First existing candidate wins; the package-relative path
# is the default when none exist yet.
def _resolve_templates_dir() -> Path:
    env = os.environ.get("HUBSPOT_EMAIL_MCP_TEMPLATES_DIR", "").strip()
    if env:
        return Path(env)
    pkg_relative = Path(__file__).resolve().parent.parent.parent / "templates"
    candidates = [pkg_relative, Path.cwd() / "templates"]
    for c in candidates:
        if c.is_dir():
            return c
    return pkg_relative


def _widget_breakpoint_role(widget: Dict) -> str:
    """Classify a widget's responsive role from styles.breakpointStyles.

    `default` visible + `mobile` hidden  -> 'desktop' twin
    `default` hidden  + `mobile` visible -> 'mobile' twin
    neither hidden (or no breakpoint styles) -> 'shared'
    """
    bp = (widget.get("styles", {}) or {}).get("breakpointStyles", {}) or {}
    default_hidden = bool((bp.get("default") or {}).get("hidden"))
    mobile_hidden = bool((bp.get("mobile") or {}).get("hidden"))
    if not default_hidden and mobile_hidden:
        return "desktop"
    if default_hidden and not mobile_hidden:
        return "mobile"
    return "shared"


def _widget_preview(kind: str, body: Dict, limit: int = 60) -> str:
    """A short, tag-stripped content preview for manifest curation."""
    if kind == "text":
        raw = body.get("html", "") or ""
        text = _TAG_RE.sub("", raw)
        import html as _htmllib
        text = _htmllib.unescape(text)
        text = _WS_RE.sub(" ", text).strip()
    elif kind == "button":
        text = (body.get("text") or "").strip()
    elif kind == "image":
        img = body.get("img") or {}
        text = (img.get("alt") or "").strip()
    else:
        text = ""
    return text[:limit]


@mcp.tool()
def get_template_manifest(email_id: str) -> Dict:
    """
    READ-ONLY curation aid. Inspect a template email and emit a DRAFT slot manifest a human
    curates once per template (then saves to templates/<name>.json for clone_email + fill_email_draft).

    Walks the email's raw widget tree and reports every fillable widget (rich_text / button_email /
    image_email) with: id, kind (text/button/image), order, breakpoint role (desktop / mobile / shared,
    read from styles.breakpointStyles.default.hidden vs mobile.hidden), and a ~60-char content preview.

    Then SUGGESTS desktop/mobile slot pairings: widgets of the same kind whose previews match and whose
    breakpoint roles are complementary (one desktop, one mobile) are almost certainly the same logical
    slot. Each suggested slot carries {kind, desktop_id, mobile_id}. This is a heuristic curation aid,
    NOT an authority: the human renames slots and confirms pairings before saving the manifest.

    Args:
        email_id: The HubSpot email id of the template (e.g. a curated TEMPLATE - ... email).

    Returns:
        Dict {template_id, name, editable_widgets: [{id, kind, order, breakpoint, preview}],
              suggested_slots: {slot_N: {kind, desktop_id, mobile_id}}, unpaired: [ids]}.
    """
    email = get_email(email_id, raw=True)
    widgets = (email.get("content", {}) or {}).get("widgets", {}) or {}

    editable: List[Dict] = []
    for wid, w in widgets.items():
        body = w.get("body", {}) or {}
        kind = _infer_widget_kind(body)
        if not kind:
            continue
        editable.append({
            "id": wid,
            "kind": kind,
            "order": w.get("order"),
            "breakpoint": _widget_breakpoint_role(w),
            "preview": _widget_preview(kind, body),
        })
    editable.sort(key=lambda d: (d["order"] if isinstance(d["order"], (int, float)) else 9999))

    # Suggest pairings: same kind + matching preview + complementary breakpoint roles.
    desktops = [e for e in editable if e["breakpoint"] == "desktop"]
    mobiles = [e for e in editable if e["breakpoint"] == "mobile"]
    used_mobile_ids: set = set()
    suggested: Dict[str, Dict] = {}
    paired_ids: set = set()
    slot_n = 0
    for d in desktops:
        match = None
        # Exact preview match first, then same-kind fallback by order proximity.
        for m in mobiles:
            if m["id"] in used_mobile_ids:
                continue
            if m["kind"] == d["kind"] and m["preview"] == d["preview"]:
                match = m
                break
        if match is None:
            for m in mobiles:
                if m["id"] in used_mobile_ids:
                    continue
                if m["kind"] == d["kind"]:
                    match = m
                    break
        if match is not None:
            used_mobile_ids.add(match["id"])
            slot_n += 1
            suggested[f"slot_{slot_n}"] = {
                "kind": d["kind"],
                "desktop_id": d["id"],
                "mobile_id": match["id"],
                "preview": d["preview"],
            }
            paired_ids.add(d["id"])
            paired_ids.add(match["id"])

    unpaired = [e["id"] for e in editable if e["id"] not in paired_ids]
    return {
        "template_id": str(email_id),
        "name": email.get("name"),
        "editable_widgets": editable,
        "suggested_slots": suggested,
        "unpaired": unpaired,
    }


@mcp.tool()
def clone_email(template_id: str, new_name: str, language: Optional[str] = None) -> Dict:
    """
    Clone a curated template email into a NEW DRAFT, preserving its layout and widget ids.

    POSTs to .../emails/clone (EmailCloneRequestVNext). The clone is always a DRAFT in the same
    Business Unit; nothing is published or sent. Because the clone preserves the template's widget
    ids, a slot manifest built once for the template applies unchanged to every clone. Follow this
    with fill_email_draft to populate the clone's content slots.

    Args:
        template_id: The HubSpot email id of the template to clone.
        new_name: Internal name for the new draft (shown in the HubSpot dashboard).
        language: Optional language code for the clone (passed through to HubSpot).

    Returns:
        Dict {id, edit_url}.
    """
    body: Dict = {"id": str(template_id), "cloneName": new_name}
    if language:
        body["language"] = language
    try:
        r = requests.post(f"{_EMAILS_BASE}/clone", headers=get_hubspot_headers(), json=body, timeout=30)
        r.raise_for_status()
    except Exception as e:
        audit_log({"event": "clone_email", "status": "error", "template_id": str(template_id),
                   "new_name": new_name, "error": str(e)})
        raise
    new_id = str(r.json().get("id"))
    edit_url = f"https://app.hubspot.com/email/{get_portal_id()}/edit/{new_id}"
    audit_log({"event": "clone_email", "status": "ok", "template_id": str(template_id),
               "new_id": new_id, "new_name": new_name, "language": language})
    return {"id": new_id, "edit_url": edit_url}


def _render_text_slot(value: str) -> str:
    """Render a text-slot value to rich_text HTML using the SAME path create_email_draft uses.

    Runs the value through parse_inline_markdown_to_blocks + resolve_data_uri_images (so NAME ->
    first-name token, inline markdown -> HTML, and any inline data-URI image is hosted), then
    concatenates the resulting text/image block HTML. No second renderer is introduced.
    """
    blocks = resolve_data_uri_images(parse_inline_markdown_to_blocks(value))
    parts: List[str] = []
    for kind, data in blocks:
        if kind == "text":
            parts.append(data)
        elif kind == "image":
            alt = (data.get("alt") or "Image").replace('"', "&quot;")
            parts.append(f'<p><img src="{data["src"]}" alt="{alt}"></p>')
        elif kind == "button":
            # A button marker inside a text slot degrades to a plain link; buttons belong in
            # button slots. Keep it visible rather than dropping content.
            parts.append(f'<p><a href="{data["url"]}">{data["text"]}</a></p>')
    return "".join(parts)


def _render_wrapped_value(value: str) -> str:
    """Render a single user-supplied text value for substitution into a wrapper placeholder.

    Wrapped slots (e.g. credential cards) hold plain title/body text inside a fixed HTML
    scaffold that already carries its own markup, so we must NOT run the value through the
    markdown -> <p> renderer (that would fight the wrapper's tags). Instead:
      1. HTML-escape the value (<, >, &) so caller text cannot break the wrapper markup,
      2. apply the NAME -> first-name personalization-token convenience (same as _render_text_slot).
    The personalization token emitted by step 2 contains no <, >, & so escaping it first then
    substituting is safe; a literal `{{ personalization_token(...) }}` the caller types survives
    because escape() leaves `{`, `}`, `(`, `)` untouched.
    """
    escaped = _html.escape(value if isinstance(value, str) else str(value), quote=False)
    return _apply_personalization(escaped)


def _render_wrapped_slot(wrapper_html: str, value, content_kind: Optional[str]) -> str:
    """Substitute a slot value into a per-breakpoint wrapper scaffold's {{field}} placeholders.

    The wrapper is fixed furniture (the marker cell + layout) authored in the manifest; its
    {{...}} placeholders are ours, never user input, so they are NOT escaped. Each user value
    is escaped + personalization-tokenised via _render_wrapped_value before substitution.

    Value shape follows content_kind:
      - 'title_body' (or a dict value): {title, body} -> {{title}}, {{body}}. Missing keys
        substitute empty. Any other dict keys map to their like-named {{key}} placeholders too.
      - plain string: -> a single {{content}} placeholder (future simple wrapped slots).
    """
    out = wrapper_html
    if isinstance(value, dict):
        for key, raw in value.items():
            out = out.replace("{{" + key + "}}", _render_wrapped_value(raw))
        # Any title_body placeholder the caller omitted collapses to empty rather than leaking literal {{title}}.
        for key in ("title", "body"):
            out = out.replace("{{" + key + "}}", "")
    else:
        out = out.replace("{{content}}", _render_wrapped_value(value))
    return out


def _read_draft_content(email_id: str) -> Dict:
    """Read the live DRAFT content buffer for an email. Raises if the email is not a DRAFT.

    Mirrors the /draft buffer read used by get_email, but enforces the hard rule that fill only
    ever writes to a draft: a non-DRAFT email is refused before any write is attempted.
    """
    headers = get_hubspot_headers()
    base = requests.get(f"{_EMAILS_BASE}/{email_id}", headers=headers, timeout=30)
    base.raise_for_status()
    email = base.json()
    state = (email.get("state") or "").upper()
    if state != "DRAFT":
        raise ValueError(
            f"fill_email_draft refuses to write to email {email_id}: state is {state!r}, not DRAFT. "
            "Clone the template first (clone_email) and fill the resulting draft."
        )
    content = email.get("content", {}) or {}
    d = requests.get(f"{_EMAILS_BASE}/{email_id}/draft", headers=headers, timeout=30)
    if d.status_code == 200 and d.json().get("content"):
        content = d.json()["content"]
    return content


@mcp.tool()
def fill_email_draft(email_id: str, slot_values: Dict, template_name: str) -> Dict:
    """
    Fill a cloned template DRAFT's content slots from a manifest, leaving all brand furniture intact.

    Loads templates/<template_name>.json (the curated slot manifest), reads the draft's live content
    buffer, and for each slot present in slot_values writes the value to BOTH its desktop and mobile
    widget twins, then PATCHes the full content back to the DRAFT buffer. HubSpot null-normalises
    flexAreas (benign, idempotent); nothing else changes. Anything not named in the manifest is fixed
    brand furniture and is never touched.

    Slot kinds and the slot_values shape they expect:
      - text:   a string. Rendered with the same markdown / NAME->first-name-token path as
                create_email_draft, written to widget body.html.
                If the manifest slot declares a `wrapper` (a per-breakpoint HTML scaffold with
                {{field}} placeholders, e.g. a credential card's marker + cell layout), the value
                is substituted INTO that wrapper instead of overwriting the widget. Value shape
                follows the slot's content_kind: 'title_body' -> {"title": ..., "body": ...}
                ({{title}}/{{body}}); a plain string -> a single {{content}} placeholder. Each
                value is HTML-escaped (NAME-token convenience preserved); the wrapper's own
                placeholders are not escaped, and the marker furniture survives untouched.
      - button: {"text": "...", "url": "..."}. Written to body.text + body.destination.
      - image:  {"src": "...", "alt": "..."}. A data:image/...;base64 src is uploaded to HubSpot
                first (via the existing image path) and the CDN URL substituted; written to body.img.

    HARD RULES: writes the DRAFT buffer only; never publishes or sends; refuses any non-DRAFT email;
    a slot with no manifest entry is reported in slots_skipped, never guessed.

    Args:
        email_id: The DRAFT email id to fill (typically a fresh clone_email result).
        slot_values: Map of slot name -> value (see kinds above). Keys must match manifest slot names.
        template_name: Manifest base name (templates/<template_name>.json) describing the template's slots.

    Returns:
        Dict {id, edit_url, slots_filled: [...], slots_skipped: [...]}.
    """
    manifest_path = _resolve_templates_dir() / f"{template_name}.json"
    if not manifest_path.exists():
        raise FileNotFoundError(
            f"No manifest at {manifest_path}. Curate one with get_template_manifest first."
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    slots = manifest.get("slots", {}) or {}

    content = _read_draft_content(email_id)
    widgets = content.get("widgets", {}) or {}

    slots_filled: List[str] = []
    slots_skipped: List[str] = []

    for slot_name, value in slot_values.items():
        spec = slots.get(slot_name)
        if not spec:
            slots_skipped.append(slot_name)
            continue
        kind = spec.get("kind")
        wrapper = spec.get("wrapper") or {}
        content_kind = spec.get("content_kind")
        # A wrapped slot fills BOTH twins, each using its own breakpoint wrapper, so its
        # body.html differs per twin. Map widget id -> the wrapper string to use for it.
        wrapper_by_id: Dict[str, str] = {}
        if wrapper:
            d_wrap = wrapper.get("desktop")
            m_wrap = wrapper.get("mobile")
            if spec.get("desktop_id") and d_wrap is not None:
                wrapper_by_id[spec["desktop_id"]] = d_wrap
            if spec.get("mobile_id") and m_wrap is not None:
                wrapper_by_id[spec["mobile_id"]] = m_wrap
        target_ids = [spec.get("desktop_id"), spec.get("mobile_id")]

        # Precompute the rendered payload once, then write to BOTH twins.
        # Wrapped text slots are computed per-twin in the write loop (each twin's wrapper differs).
        if kind == "text" and not wrapper:
            html = _render_text_slot(value if isinstance(value, str) else str(value))
        elif kind == "image":
            data = value if isinstance(value, dict) else {"src": value}
            src = data.get("src", "")
            alt = data.get("alt", "Image")
            # Route data-URI images through the existing host-first path.
            resolved = resolve_data_uri_images([("image", {"src": src, "alt": alt})])
            if not resolved:
                # Upload failed and the image block was dropped; skip rather than write a bad src.
                slots_skipped.append(slot_name)
                continue
            _, rdata = resolved[0]
            src, alt = rdata["src"], rdata.get("alt", alt)

        wrote_any = False
        for wid in target_ids:
            if not wid or wid not in widgets:
                continue
            body = widgets[wid].setdefault("body", {})
            if kind == "text":
                if wid in wrapper_by_id:
                    # Wrapped slot: substitute the value into THIS twin's breakpoint wrapper,
                    # preserving the marker furniture. Do not overwrite the whole widget body.
                    body["html"] = _render_wrapped_slot(wrapper_by_id[wid], value, content_kind)
                else:
                    body["html"] = html
            elif kind == "button":
                data = value if isinstance(value, dict) else {}
                if "text" in data:
                    body["text"] = data["text"]
                if "url" in data:
                    body["destination"] = data["url"]
            elif kind == "image":
                img = body.setdefault("img", {})
                img["src"] = src
                img["alt"] = alt
            wrote_any = True
        if wrote_any:
            slots_filled.append(slot_name)
        else:
            slots_skipped.append(slot_name)

    try:
        patch = requests.patch(
            f"{_EMAILS_BASE}/{email_id}/draft",
            headers=get_hubspot_headers(),
            json={"content": content},
            timeout=30,
        )
        patch.raise_for_status()
    except Exception as e:
        audit_log({"event": "fill_email_draft", "status": "error", "email_id": str(email_id),
                   "template_name": template_name, "slots_filled": slots_filled,
                   "slots_skipped": slots_skipped, "error": str(e)})
        raise

    edit_url = f"https://app.hubspot.com/email/{get_portal_id()}/edit/{email_id}"
    audit_log({"event": "fill_email_draft", "status": "ok", "email_id": str(email_id),
               "template_name": template_name, "slots_filled": slots_filled,
               "slots_skipped": slots_skipped})
    return {"id": str(email_id), "edit_url": edit_url,
            "slots_filled": slots_filled, "slots_skipped": slots_skipped}


# --------------------------------------------------------------------------------------
# Phase 4: layout composer — mint a designed, clone-and-fillable template FROM SCRATCH.
#
# compose_email_draft() takes a structured layout spec (sections -> columns -> widgets) and
# emits it via the SAME create->PATCH mechanics build_native_email_content uses, reusing
# every relevant existing helper (get_hubspot_headers, resolve_business_unit,
# resolve_data_uri_images, _render_wrapped_slot, get_portal_id) rather than re-implementing
# markdown / image / button / footer / wrapper-substitution logic. It also WRITES the
# templates/<slug>.json slot manifest itself — the composer is the only code that knows
# every widget id and twin pairing at emit time — so the minted template is immediately
# clone_email + fill_email_draft-ready, exactly like a human-curated template.
# See PHASE4-LAYOUT-COMPOSER-SPEC.md for the full design + de-risk findings this builds on.
#
# Twinning model:
#   - "shared" widget: ONE physical widget, no styles.breakpointStyles. Used when content is
#     identical on desktop/mobile (plain text, images, buttons, footer). Its manifest slot
#     sets desktop_id == mobile_id (same id) so fill_email_draft's dual-write is a harmless,
#     idempotent double-write to the same widget.
#   - "twinned" widget PAIR: TWO physical widgets (a `-d` and `-m` id), each carrying
#     styles.breakpointStyles toggling `hidden` for the opposite breakpoint (the proven live
#     pattern). Used for any `wrapper`-bearing widget (its wrapper HTML legitimately differs
#     per breakpoint, e.g. smaller mobile font sizes) and for every widget inside a
#     multi-column row (columns cannot render side-by-side on a narrow mobile screen).
#   - multi-column SECTION duplication: a whole extra section (not just a widget pair) is
#     emitted for any column-count > 1 row: a desktop section (stack:"NONE", N columns) plus
#     a mobile-twin section (single width-12 column, the row's widgets' mobile twins stacked
#     top-to-bottom in the same left-to-right reading order). This is the de-risk doc's
#     default pattern for the "does a 3-col row need an explicit mobile twin" unknown.
# --------------------------------------------------------------------------------------

_LAYOUT_BUTTON_MODULE_ID = 1976948


def _slugify(text: str) -> str:
    """Filesystem/manifest-safe slug: lowercase, alnum + hyphens, collapsed. Never empty."""
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or "template"


def _layout_style_settings(theme: Dict) -> Dict:
    """Map a layout spec's `theme` block to styleSettings.

    Only `page_bg` -> backgroundColor and `body_bg` -> bodyColor are emitted: these are the
    TWO keys the de-risk test proved HubSpot accepts as a partial styleSettings payload (it
    fills in the rest with defaults). Other theme fields (button_color, primary_color,
    h1_size, h2_size) are NOT proven styleSettings keys, so they are deliberately not
    invented here — button_color instead seeds the default button widget colour, and
    primary_color/h1_size/h2_size are documentation for whoever authors a layout spec's own
    widget `html` (which already carries literal inline styles), not consumed programmatically.
    """
    style: Dict = {}
    if theme.get("page_bg"):
        style["backgroundColor"] = theme["page_bg"]
    if theme.get("body_bg"):
        style["bodyColor"] = theme["body_bg"]
    return style


def _layout_section_style(section: Dict) -> Dict:
    """Build a Section's `style` block: padding + optional bg/radius.

    IMPORTANT (found empirically while running the Phase 4 test-gate — the PHASE4 doc's
    de-risk finding undersold this): HubSpot's top-level `style` object has NO border-radius
    fields at all (unrecognized keys there are silently dropped, no error). Border radius
    ONLY round-trips when placed inside `style.breakpointStyles.{default,mobile}` — the SAME
    place backgroundColor is (also) echoed. So both bg and radius are written into
    breakpointStyles as the functioning copy; backgroundColor is additionally mirrored at the
    top level (confirmed to survive there too, unlike radius) for the editor's convenience.
    """
    top, bottom = (section.get("padding") or [20, 20])
    style: Dict = {"paddingTop": f"{top}px", "paddingBottom": f"{bottom}px"}
    bg = section.get("bg")
    radius = section.get("radius")
    bp_override: Dict = {}
    if bg:
        style["backgroundColor"] = bg
        bp_override["backgroundColor"] = bg
    if radius:
        r = f"{radius}px"
        bp_override.update({
            "borderTopLeftRadius": r, "borderTopRightRadius": r,
            "borderBottomLeftRadius": r, "borderBottomRightRadius": r,
        })
    if bp_override:
        style["breakpointStyles"] = {"default": dict(bp_override), "mobile": dict(bp_override)}
    return style


def _layout_twin_styles(role: str) -> Dict:
    """widget['styles'] for a given breakpoint role: 'desktop' -> visible only on desktop,
    'mobile' -> visible only on mobile, anything else (e.g. 'shared') -> no toggle at all."""
    if role == "desktop":
        return {"breakpointStyles": {"default": {"hidden": False}, "mobile": {"hidden": True}}}
    if role == "mobile":
        return {"breakpointStyles": {"default": {"hidden": True}, "mobile": {"hidden": False}}}
    return {}


@mcp.tool()
def compose_email_draft(layout: Dict, brand: Optional[str] = None, email_name: Optional[str] = None) -> Dict:
    """
    Mint a POLISHED, custom-designed marketing-email DRAFT from a structured layout spec —
    multi-column rows, coloured/rounded section panels, styled cards, the native pill button,
    themed styleSettings, and desktop/mobile twins — programmatically, via the SAME
    create->PATCH mechanics build_native_email_content uses (reusing its helpers:
    get_hubspot_headers, resolve_business_unit, resolve_data_uri_images, _render_wrapped_slot,
    get_portal_id — no markdown/image/button/footer/wrapper logic is re-implemented). The
    output is a first-class clone-and-fillable template: get_template_manifest detects its
    slots, and clone_email + fill_email_draft work on it exactly like a human-curated
    template. This FEEDS the existing clone-and-fill runtime; it does not replace it —
    create_email_draft, clone_email, fill_email_draft, and get_template_manifest are all
    unchanged (additive sibling tool).

    Args:
        layout: The layout spec (see PHASE4-LAYOUT-COMPOSER-SPEC.md):
            {"name": str, "subject": str,
             "theme": {"page_bg", "body_bg", "button_color", "primary_color", "h1_size",
                       "h2_size"} (all optional; only page_bg/body_bg feed styleSettings —
                       see _layout_style_settings),
             "sections": [Section, ...]}.
            Section = {"id": str, "bg": "#RRGGBB"?, "radius": int?, "padding": [top,bottom]?,
                       "fixed": bool?, "columns": [Column, ...]}.
              `fixed: true` marks the WHOLE section as brand furniture: any `slot` named on
              its widgets is ignored (never written to the manifest).
              len(columns) == 1  -> single-column section. A widget with no `wrapper` is
                  emitted as ONE shared widget (identical on desktop/mobile). A widget WITH
                  a `wrapper` is still twinned (see below) even inside a single-column
                  section, because its wrapper legitimately differs per breakpoint.
              len(columns) > 1   -> multi-column ROW. Emits a desktop section
                  (style.stack="NONE", the row's columns side by side) PLUS an auto mobile-twin
                  section (one width-12 column, every widget's mobile twin stacked in the same
                  left-to-right reading order). Every widget in a multi-column row is twinned.
            Column = {"width": int (1..12, default 12/n), "widgets": [Widget, ...]}.
            Widget (one of):
              {"type": "richtext", "slot": str?, "html": str?,
               "wrapper": {"desktop": str, "mobile": str}?, "content_kind": "title_body"?,
               "content": dict|str?}
                - No `wrapper`: `html` is the literal rich_text body (author-supplied HTML).
                - With `wrapper`: `content` (required) is the INITIAL value substituted into
                  the wrapper via the SAME _render_wrapped_slot() fill_email_draft uses at
                  fill time — 'title_body' -> {"title":..., "body":...} -> {{title}}/{{body}}
                  placeholders; a plain string -> a single {{content}} placeholder. `html` is
                  ignored when `wrapper` is set. The wrapper (with its placeholders intact)
                  is what gets written into the manifest slot, so a later fill_email_draft
                  call substitutes fresh content into the identical scaffold.
              {"type": "button", "slot": str?, "text": str, "url": str, "color": "#RRGGBB"?,
               "radius": int? (default 40)}
              {"type": "image", "slot": str?, "src": str?, "alt": str?}
                A `data:image/...;base64,...` src is uploaded to HubSpot first (via
                resolve_data_uri_images, the same path create_email_draft uses); an
                already-hosted `https://` src passes through unchanged.
              {"type": "footer"}
                Emits the branded @hubspot/email_footer from the brand config
                (footer_html/footer_bg), same shape build_native_email_content uses. Never a
                slot, regardless of `slot`/`fixed`.
            A widget with a `slot` name, inside a non-`fixed` section, is fillable and is
            recorded in the emitted manifest; everything else is brand furniture and is
            never written as a slot.
        brand: Optional brand key (e.g. 'edanz') resolved to a Business Unit + defaults
            (button_color, footer_html, footer_bg) via config['brands'], same as
            create_email_draft. Omit for the default / single-BU portal.
        email_name: Optional internal HubSpot name. Defaults to layout['name'] or the subject.

    Returns:
        Dict {email_id, email_url, status ('draft'), manifest_path, slots}. `slots` is the
        same slot map written to templates/<slug>.json: {slot_name: {kind, desktop_id,
        mobile_id, [wrapper, content_kind]}}.
    """
    brand_cfg = (config.get("brands", {}).get(brand) or {}) if brand else {}
    business_unit_id = resolve_business_unit(brand)
    office_location_id = brand_cfg.get("office_location_id")
    default_button_color = brand_cfg.get("button_color")
    default_footer_html = brand_cfg.get("footer_html")
    default_footer_bg = brand_cfg.get("footer_bg")

    theme = layout.get("theme", {}) or {}
    theme_button_color = theme.get("button_color") or default_button_color or "#0B5394"

    name = email_name or layout.get("name") or layout.get("subject") or "Untitled Template"
    subject = layout.get("subject") or name

    headers = get_hubspot_headers()
    payload = {"name": name, "subject": subject, "emailType": "BATCH_EMAIL"}
    if business_unit_id:
        payload["businessUnitId"] = business_unit_id
    if office_location_id:
        payload["subscriptionDetails"] = {"officeLocationId": office_location_id}

    email_id = None
    try:
        r = requests.post("https://api.hubapi.com/marketing/v3/emails", headers=headers, json=payload, timeout=30)
        r.raise_for_status()
        created = r.json()
        email_id = created.get("id")
        portal_id = created.get("portalId") or get_portal_id()

        widgets: Dict[str, Dict] = {}
        sections: List[Dict] = []
        slots: Dict[str, Dict] = {}
        order_state = {"n": 0}

        def next_order() -> int:
            order_state["n"] += 1
            return order_state["n"]

        def stable_id(section_id: str, slot: Optional[str], col_idx: int, w_idx: int) -> str:
            return f"w-{slot}" if slot else f"w-{section_id}-{col_idx}-{w_idx}"

        def widget_base(wid: str, role: str) -> Dict:
            return {"id": wid, "name": wid, "type": "module", "order": next_order(),
                     "css": {}, "child_css": {}, "styles": _layout_twin_styles(role)}

        def emit_richtext(wid: str, html: str, role: str) -> None:
            w = widget_base(wid, role)
            w["body"] = {"path": "@hubspot/rich_text", "css_class": "dnd-module",
                         "html": html, "schema_version": 2}
            widgets[wid] = w

        def emit_image(wid: str, wspec: Dict, role: str) -> None:
            src = wspec.get("src") or ""
            alt = wspec.get("alt") or "Image"
            if src.startswith("data:"):
                resolved = resolve_data_uri_images([("image", {"src": src, "alt": alt})])
                src = resolved[0][1]["src"] if resolved else ""
            w = widget_base(wid, role)
            w["body"] = {"path": "@hubspot/image_email", "img": {"src": src, "alt": alt},
                         "schema_version": 2}
            widgets[wid] = w

        def emit_button(wid: str, wspec: Dict, role: str) -> None:
            color = wspec.get("color") or theme_button_color
            radius = wspec.get("radius", 40)
            w = widget_base(wid, role)
            w["module_id"] = _LAYOUT_BUTTON_MODULE_ID
            w["body"] = {"module_id": _LAYOUT_BUTTON_MODULE_ID, "text": wspec.get("text", ""),
                         "destination": wspec.get("url", "#"), "font_color": "#ffffff",
                         "corner_radius": radius, "inner_horizontal_padding": 42,
                         "inner_vertical_padding": 15,
                         "style": {"background_color": {"color": color, "opacity": 100}},
                         "schema_version": 2}
            widgets[wid] = w

        def emit_footer(wid: str) -> None:
            w = widget_base(wid, "shared")
            if default_footer_html:
                w["body"] = {"path": "@hubspot/email_footer", "display": "custom",
                             "footer_html": default_footer_html, "align": "center",
                             "unsubscribe_link_type": "both",
                             "font": {"color": "#ffffff", "font": "Arial, sans-serif",
                                      "size": {"units": "px", "value": 12}},
                             "schema_version": 2}
            else:
                w["body"] = {"path": "@hubspot/email_footer", "align": "center",
                             "unsubscribe_link_type": "both", "schema_version": 2}
            widgets[wid] = w

        def emit_shared(section_id: str, col_idx: int, w_idx: int, wspec: Dict, section_fixed: bool) -> str:
            """Emit ONE physical widget shared across breakpoints. Returns its id."""
            wtype = wspec.get("type")
            slot = None if section_fixed else wspec.get("slot")
            wid = stable_id(section_id, slot, col_idx, w_idx)
            if wtype == "richtext":
                emit_richtext(wid, wspec.get("html", ""), "shared")
                kind = "text"
            elif wtype == "image":
                emit_image(wid, wspec, "shared")
                kind = "image"
            elif wtype == "button":
                emit_button(wid, wspec, "shared")
                kind = "button"
            elif wtype == "footer":
                emit_footer(wid)
                return wid
            else:
                raise ValueError(f"compose_email_draft: unknown widget type {wtype!r}")
            if slot:
                slots[slot] = {"kind": kind, "desktop_id": wid, "mobile_id": wid}
            return wid

        def emit_twinned(section_id: str, col_idx: int, w_idx: int, wspec: Dict,
                          section_fixed: bool) -> Tuple[str, str]:
            """Emit a DESKTOP + MOBILE widget pair. Returns (desktop_id, mobile_id)."""
            wtype = wspec.get("type")
            slot = None if section_fixed else wspec.get("slot")
            base = stable_id(section_id, slot, col_idx, w_idx)
            d_id, m_id = f"{base}-d", f"{base}-m"
            wrapper = wspec.get("wrapper") or {}
            content_kind = wspec.get("content_kind")

            if wtype == "richtext":
                if wrapper:
                    content = wspec.get("content", "")
                    d_html = _render_wrapped_slot(wrapper.get("desktop", ""), content, content_kind)
                    m_html = _render_wrapped_slot(wrapper.get("mobile", ""), content, content_kind)
                else:
                    d_html = m_html = wspec.get("html", "")
                emit_richtext(d_id, d_html, "desktop")
                emit_richtext(m_id, m_html, "mobile")
                kind = "text"
            elif wtype == "image":
                emit_image(d_id, wspec, "desktop")
                emit_image(m_id, wspec, "mobile")
                kind = "image"
            elif wtype == "button":
                emit_button(d_id, wspec, "desktop")
                emit_button(m_id, wspec, "mobile")
                kind = "button"
            elif wtype == "footer":
                # Footers are never twinned/multi-col in practice; degrade to a single shared
                # widget referenced from both slots rather than fail on unanticipated layouts.
                emit_footer(d_id)
                return d_id, d_id
            else:
                raise ValueError(f"compose_email_draft: unknown widget type {wtype!r}")

            if slot:
                entry = {"kind": kind, "desktop_id": d_id, "mobile_id": m_id}
                if wtype == "richtext" and wrapper:
                    entry["wrapper"] = wrapper
                    if content_kind:
                        entry["content_kind"] = content_kind
                slots[slot] = entry
            return d_id, m_id

        for s_idx, section in enumerate(layout.get("sections", []) or []):
            section_id = section.get("id") or f"section-{s_idx}"
            columns = section.get("columns") or []
            fixed = bool(section.get("fixed"))
            style = _layout_section_style(section)

            if len(columns) <= 1:
                col = columns[0] if columns else {"widgets": []}
                col_widget_ids: List[str] = []
                for w_idx, wspec in enumerate(col.get("widgets", []) or []):
                    if wspec.get("wrapper") and not fixed:
                        d_id, m_id = emit_twinned(section_id, 0, w_idx, wspec, fixed)
                        col_widget_ids.extend([d_id, m_id])
                    else:
                        wid = emit_shared(section_id, 0, w_idx, wspec, fixed)
                        col_widget_ids.append(wid)
                sections.append({
                    "id": section_id,
                    "columns": [{"id": f"{section_id}-col-0", "width": 12, "widgets": col_widget_ids}],
                    "style": style,
                })
            else:
                n = len(columns)
                default_width = max(1, 12 // n)
                desktop_cols: List[Dict] = []
                mobile_widget_ids: List[str] = []
                for c_idx, col in enumerate(columns):
                    d_ids_this_col: List[str] = []
                    for w_idx, wspec in enumerate(col.get("widgets", []) or []):
                        d_id, m_id = emit_twinned(section_id, c_idx, w_idx, wspec, fixed)
                        d_ids_this_col.append(d_id)
                        mobile_widget_ids.append(m_id)
                    desktop_cols.append({"id": f"{section_id}-col-{c_idx}",
                                         "width": col.get("width", default_width),
                                         "widgets": d_ids_this_col})
                desktop_style = dict(style)
                desktop_style["stack"] = "NONE"
                sections.append({"id": f"{section_id}-d", "columns": desktop_cols, "style": desktop_style})
                sections.append({
                    "id": f"{section_id}-m",
                    "columns": [{"id": f"{section_id}-m-col-0", "width": 12, "widgets": mobile_widget_ids}],
                    "style": style,
                })

        style_settings = _layout_style_settings(theme)
        patch_body = {"content": {"templatePath": "@hubspot/email/dnd/Start_from_scratch.html",
                                   "styleSettings": style_settings,
                                   "flexAreas": {"main": {"sections": sections}},
                                   "widgets": widgets}}
        patch = requests.patch(f"https://api.hubapi.com/marketing/v3/emails/{email_id}/draft",
                               headers=headers, json=patch_body, timeout=30)
        if patch.status_code != 200:
            logger.error(f"compose_email_draft PATCH failed: {patch.text[:500]}")
        patch.raise_for_status()

        slug = _slugify(name)
        templates_dir = _resolve_templates_dir()
        templates_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = templates_dir / f"{slug}.json"
        manifest = {"template_id": str(email_id), "name": name, "slots": slots}
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

        # Belt-and-suspenders cross-check (spec step 6): ask the independent detector to
        # confirm every widget id the composer just wrote actually exists and is fillable.
        # Read-only, never raises — a mismatch is logged, not fatal, since the composer's
        # own bookkeeping is authoritative for the manifest it just wrote.
        try:
            detected = get_template_manifest(str(email_id))
            detected_ids = {e["id"] for e in detected.get("editable_widgets", [])}
            known_ids = {wid for slot in slots.values() for wid in (slot["desktop_id"], slot["mobile_id"])}
            missing = known_ids - detected_ids
            if missing:
                logger.warning(f"compose_email_draft: {len(missing)} composed widget id(s) "
                               f"not detected by get_template_manifest: {sorted(missing)}")
        except Exception as exc:
            logger.warning(f"compose_email_draft: manifest cross-check skipped ({exc})")

    except Exception as e:
        audit_log({"event": "compose_email_draft", "status": "error", "brand": brand,
                   "email_id": str(email_id) if email_id else None, "email_name": name, "error": str(e)})
        raise

    result = {
        "email_id": str(email_id),
        "email_url": f"https://app.hubspot.com/email/{portal_id}/edit/{email_id}",
        "status": "draft",
        "manifest_path": str(manifest_path),
        "slots": slots,
    }
    audit_log({"event": "compose_email_draft", "status": "ok", "brand": brand,
               "email_id": str(email_id), "email_name": name, "slots": list(slots.keys())})
    logger.info(f"Composed draft: {result['email_url']} ({len(slots)} slot(s))")
    return result


# ---------------------------------------------------------------------------------------
# Forms and workflows (task VND-11). Taken from the HubSpot builder (vendor-replacement-tools,
# hubspot_builder/hsb.py, commands `form` and `workflow`). A form is always a NEW form, copied
# from an existing one; a workflow is always created switched off. These tools never change,
# publish, send, delete or switch on anything: _guarded_call refuses those calls before they
# leave the server, whatever the caller asks.
# ---------------------------------------------------------------------------------------
_HS_API = "https://api.hubapi.com"
# The only HubSpot calls these tools may make. Form ids are GUIDs; workflow ids are numbers.
_FW_ALLOWED = [
    ("GET", r"/marketing/v3/forms/?"),
    ("GET", r"/marketing/v3/forms/[0-9A-Za-z-]+"),
    ("GET", r"/automation/v4/flows/?"),
    ("GET", r"/automation/v4/flows/[0-9]+"),
    ("POST", r"/marketing/v3/forms/?"),
    ("POST", r"/automation/v4/flows/?"),
    # Pages, blog posts, lists and properties (task VND-14).
    ("GET", r"/cms/v3/pages/(landing|site)-pages/?"),
    ("GET", r"/cms/v3/pages/(landing|site)-pages/[0-9]+(/draft)?"),
    ("POST", r"/cms/v3/pages/landing-pages/clone"),
    ("PATCH", r"/cms/v3/pages/(landing|site)-pages/[0-9]+/draft"),
    ("POST", r"/cms/v3/pages/(landing|site)-pages/ab-test/create-variation"),
    ("GET", r"/cms/v3/blogs/posts/?"),
    ("GET", r"/cms/v3/blogs/posts/[0-9]+(/draft)?"),
    ("POST", r"/cms/v3/blogs/posts/clone"),
    ("PATCH", r"/cms/v3/blogs/posts/[0-9]+/draft"),
    ("GET", r"/crm/v3/lists/[0-9]+"),
    ("POST", r"/crm/v3/lists/search"),
    ("POST", r"/crm/v3/lists/?"),
    ("GET", r"/crm/v3/properties/(contacts|companies|deals|tickets)"),
    ("POST", r"/crm/v3/properties/(contacts|companies|deals|tickets)"),
]
# Fields a draft edit (PATCH) may send. Anything else, such as a publish date or a state,
# is refused.
_PROPERTY_KEYS = {"name", "label", "type", "fieldType", "groupName", "description", "options", "displayOrder"}
_DRAFT_PATCH_KEYS = {"name", "layoutSections", "widgets", "htmlTitle", "slug", "metaDescription",
                     "postBody", "postSummary"}
# Words that mark a publish, send, schedule or go-live call (as in the builder).
_FW_FORBIDDEN = re.compile(r"publish|push-live|schedule|/send|/reset", re.I)
# Fields HubSpot sets itself; dropped when a form or workflow is copied.
_FW_STRIP = ("id", "createdAt", "updatedAt", "archivedAt", "revisionId", "uuid", "crmObjectCreationStatus")


class GuardRefused(Exception):
    """A HubSpot call the form and workflow tools are not allowed to make."""


def _guarded_call(method: str, path: str, body: Optional[Dict] = None, params: Optional[Dict] = None,
                  writable_ids: frozenset = frozenset(), new_copy: bool = False):
    """Make one HubSpot call for the form and workflow tools, or refuse it before it is sent.

    Refused: any method other than GET, POST and PATCH; any path off _FW_ALLOWED; any publish, send,
    schedule or reset path; a workflow POST whose body does not say isEnabled false; dot
    segments or backslashes in a path; a draft edit (PATCH) on an id the calling tool did not
    create or open in the same call (`writable_ids`), or with a field off _DRAFT_PATCH_KEYS, or that
    changes a name or address on anything but a new copy (`new_copy`); and a property POST with a
    key off _PROPERTY_KEYS or for a calculated or rollup property. Returns (status_code, json_dict).
    """
    if ".." in path or "%2e" in path.lower() or "\\" in path:
        raise GuardRefused(f"{path}: dot segments and backslashes are not allowed in a path")
    if method != "GET" and _FW_FORBIDDEN.search(path):
        raise GuardRefused(f"{method} {path}: publish, send and schedule calls are not allowed")
    if not any(m == method and re.fullmatch(p, path) for m, p in _FW_ALLOWED):
        raise GuardRefused(f"{method} {path}: not on the list of calls these HubSpot tools may make")
    if path.startswith("/automation/") and method == "POST":
        if not isinstance(body, dict) or body.get("isEnabled") is not False:
            raise GuardRefused("a workflow must be created with isEnabled false")
    if method == "PATCH":
        obj_id = re.search(r"/([0-9]+)/draft$", path).group(1)
        if obj_id not in writable_ids:
            raise GuardRefused(f"{path}: a draft may be edited only by the tool call that created or opened it")
        extra = sorted(set(body or {}) - _DRAFT_PATCH_KEYS)
        if not isinstance(body, dict) or extra:
            raise GuardRefused(f"{path}: a draft edit may not set {extra}")
        if not new_copy and {"slug", "name"} & set(body):
            raise GuardRefused(f"{path}: an existing page's draft may not change its name or address")
    if path.startswith("/crm/v3/properties/") and method == "POST":
        ft = str((body or {}).get("fieldType", "")) + str((body or {}).get("type", ""))
        if not isinstance(body, dict) or set(body) - _PROPERTY_KEYS or re.search(r"calculation|rollup", ft, re.I):
            raise GuardRefused("calculated and rollup properties fill records at once; a person creates those in HubSpot")
    kwargs: Dict = {"headers": get_hubspot_headers(), "timeout": 30}
    if params:
        kwargs["params"] = params
    if method == "GET":
        r = requests.get(_HS_API + path, **kwargs)
    elif method == "PATCH":
        r = requests.patch(_HS_API + path, json=body, **kwargs)
    else:
        r = requests.post(_HS_API + path, json=body, **kwargs)
    try:
        data = r.json() if r.text else {}
    except ValueError:
        data = {"raw": r.text[:300]}
    return r.status_code, data if isinstance(data, dict) else {"raw": data}


def _hs_failure(what: str, code: int, data: Dict, scope: str) -> str:
    msg = f"{what} failed: HubSpot answered {code} {data.get('message', '')}".strip()
    if code == 403 or data.get("category") == "MISSING_SCOPES":
        msg += (f". The server's HubSpot private app may lack the `{scope}` scope; "
                "a HubSpot super admin adds it in Settings, Integrations, Private apps.")
    return msg


def _form_field_names(form: Dict) -> List[str]:
    return [f.get("name") for g in form.get("fieldGroups", []) for f in g.get("fields", [])]


def _apply_form_changes(body: Dict, field_labels: Dict, remove_fields: List, required: Dict,
                        hidden: Dict, field_options: Dict, add_fields: List) -> Dict:
    """Change the copied form's fields. Raises on any field name the template does not have."""
    groups = body.get("fieldGroups", [])
    names = _form_field_names(body)
    asked = (list(field_labels) + list(remove_fields) + list(required) + list(hidden)
             + list(field_options) + [x.get("after") for x in add_fields])
    unknown = sorted({str(n) for n in asked if n not in names})
    if unknown:
        raise ValueError(f"fields {unknown} are not on the template form. Its fields are: {names}")
    for g in groups:
        for f in g.get("fields", []):
            n = f.get("name")
            if n in field_labels:
                f["label"] = field_labels[n]
            if n in required:
                f["required"] = bool(required[n])
            if n in hidden:
                f["hidden"] = bool(hidden[n])
            if n in field_options:
                if "options" not in f:
                    raise ValueError(f"field {n} has no options to change (type {f.get('fieldType')})")
                f["options"] = [{"label": o["label"], "value": o["value"], "displayOrder": i, "description": ""}
                                for i, o in enumerate(field_options[n])]
    for add in add_fields:
        if not isinstance(add.get("field"), dict) or not add["field"].get("name"):
            raise ValueError("each add_fields item needs 'after' (a field name) and 'field' (HubSpot field JSON with a name)")
        extra = sorted(set(add["field"]) - _ADD_FIELD_KEYS)
        if extra:
            raise ValueError(f"an added field may only set {sorted(_ADD_FIELD_KEYS)}; not allowed: {extra}")
        for g in groups:
            ns = [f.get("name") for f in g.get("fields", [])]
            if add["after"] in ns:
                g["fields"].insert(ns.index(add["after"]) + 1, add["field"])
                break
    gone = set(remove_fields)
    for g in groups:
        g["fields"] = [f for f in g.get("fields", []) if f.get("name") not in gone]
    body["fieldGroups"] = [g for g in groups if g.get("fields")]
    return body


def _flow_run_order(flow: Dict) -> List[Dict]:
    """A workflow's actions in the order it runs them. Raises if the workflow branches."""
    acts = {str(x.get("actionId")): x for x in flow.get("actions", [])}
    order, nxt, seen = [], str(flow.get("startActionId", "")), set()
    while nxt in acts and nxt not in seen:
        seen.add(nxt)
        act = acts[nxt]
        order.append(act)
        nxt = str((act.get("connection") or {}).get("nextActionId", ""))
    if len(order) != len(acts):
        raise ValueError("the template workflow branches or has steps off the main path. "
                         "Pick a straight-line template, or build this one in HubSpot.")
    return order


_FORM_ID_RE = re.compile(r"[0-9A-Za-z-]{1,64}")
_FLOW_ID_RE = re.compile(r"[0-9]{1,20}")
# Keys a caller may set on a field added with add_fields. Anything else (for example a
# default value that would write a CRM property) is refused.
_ADD_FIELD_KEYS = {"name", "label", "fieldType", "objectTypeId", "required", "hidden",
                   "placeholder", "description", "options", "validation"}


def _check_id(value, pattern, what: str) -> str:
    v = str(value or "").strip()
    if not pattern.fullmatch(v):
        raise ValueError(f"{what} must be a HubSpot id (got {v!r})")
    return v


def _check_new_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("a name is required")
    return name


@mcp.tool()
def list_forms(search: Optional[str] = None, limit: int = 50, after: Optional[str] = None) -> Dict:
    """
    READ-ONLY. List HubSpot forms, to pick one to copy with create_form.

    Args:
        search: Optional case-insensitive text matched against the form name (on each fetched page).
        limit: Max forms to fetch (default 50, capped at 100).
        after: Optional pagination cursor from a previous call's `next_after`.

    Returns:
        Dict {count, forms: [{id, name, formType, createdAt, updatedAt, fields: [field names]}], next_after}.
    """
    params: Dict = {"limit": max(1, min(int(limit), 100))}
    if after:
        params["after"] = after
    code, data = _guarded_call("GET", "/marketing/v3/forms", params=params)
    if code != 200:
        raise RuntimeError(_hs_failure("Reading forms", code, data, "forms"))
    forms = [{"id": f.get("id"), "name": f.get("name"), "formType": f.get("formType"),
              "createdAt": f.get("createdAt"), "updatedAt": f.get("updatedAt"),
              "fields": _form_field_names(f)} for f in data.get("results", [])]
    if search:
        forms = [f for f in forms if search.lower() in (f.get("name") or "").lower()]
    return {"count": len(forms), "forms": forms,
            "next_after": (data.get("paging") or {}).get("next", {}).get("after")}


@mcp.tool()
def create_form(
    template_form_id: str,
    name: str,
    field_labels: Optional[Dict[str, str]] = None,
    remove_fields: Optional[List[str]] = None,
    required: Optional[Dict[str, bool]] = None,
    hidden: Optional[Dict[str, bool]] = None,
    field_options: Optional[Dict[str, List[Dict[str, str]]]] = None,
    add_fields: Optional[List[Dict]] = None,
    redirect_url: Optional[str] = None,
    dry_run: bool = False,
) -> Dict:
    """
    Create a NEW HubSpot form by copying an existing one under a new name, with field changes.

    Never changes the template or any other existing form. A form has no draft state in HubSpot:
    the new form does nothing until a person places it on a page and publishes that page.
    Use list_forms to find the template and its field names. Run with dry_run=True first to see
    the fields the new form will have.

    Args:
        template_form_id: Id of the form to copy (from list_forms).
        name: Name of the new form. Test forms start with "ZZZ TEST".
        field_labels: {field name: new label}.
        remove_fields: Field names to leave out.
        required: {field name: true/false}.
        hidden: {field name: true/false}.
        field_options: {field name: [{"label": ..., "value": ...}]} for a dropdown, radio or checkbox field.
        add_fields: [{"after": field name, "field": HubSpot field JSON}] to add a field after another.
        redirect_url: Optional page to send people to after they submit.
        dry_run: When True, build the new form and return its fields without creating anything.

    Returns:
        Dict {id, name, edit_url, fields} (or {dry_run: true, name, fields} on a dry run).
    """
    name = _check_new_name(name)
    tid = _check_id(template_form_id, _FORM_ID_RE, "template_form_id")
    if redirect_url and not re.fullmatch(r"https://[^\s\"'<>]+", redirect_url.strip()):
        raise ValueError("redirect_url must be a full https:// address")
    code, tmpl = _guarded_call("GET", f"/marketing/v3/forms/{tid}")
    if code != 200:
        raise RuntimeError(_hs_failure("Reading the template form", code, tmpl, "forms"))
    body = {k: v for k, v in tmpl.items() if k not in _FW_STRIP}
    body["name"] = name
    # HubSpot's forms API requires createdAt on a new form (400 "required fields were not
    # set: [createdAt]" without it, tested 4 Dec 2026). The copy gets the time of creation.
    body["createdAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    if redirect_url:
        if not isinstance(body.get("configuration"), dict):
            body["configuration"] = {}
        body["configuration"]["postSubmitAction"] = {"type": "redirect_url", "value": redirect_url.strip()}
    _apply_form_changes(body, field_labels or {}, remove_fields or [], required or {}, hidden or {},
                        field_options or {}, add_fields or [])
    fields = _form_field_names(body)
    if dry_run:
        return {"dry_run": True, "name": name, "template_form_id": tid, "fields": fields}
    audit_log({"event": "create_form", "status": "attempt", "template_form_id": tid, "name": name})
    try:
        code, res = _guarded_call("POST", "/marketing/v3/forms", body)
    except Exception as exc:
        audit_log({"event": "create_form", "status": "error", "template_form_id": tid, "name": name,
                   "error": f"{type(exc).__name__}: {exc}"[:300],
                   "note": "HubSpot may have created the form; search for the name before retrying"})
        raise
    if code not in (200, 201) or not res.get("id"):
        audit_log({"event": "create_form", "status": "error", "template_form_id": tid, "name": name,
                   "error": f"HTTP {code} {res.get('message', '')}"[:300]})
        raise RuntimeError(_hs_failure("Creating the form", code, res, "forms"))
    fid = str(res["id"])
    edit_url = f"https://app.hubspot.com/forms/{get_portal_id()}/editor/{fid}/edit/form"
    audit_log({"event": "create_form", "status": "ok", "template_form_id": tid, "new_id": fid, "name": name})
    return {"id": fid, "name": name, "edit_url": edit_url, "fields": fields,
            "note": "A new form. It is on no page until a person places it on one and publishes that page."}


@mcp.tool()
def list_workflows(search: Optional[str] = None, limit: int = 50, after: Optional[str] = None) -> Dict:
    """
    READ-ONLY. List HubSpot workflows, to pick one to copy with create_workflow.

    Args:
        search: Optional case-insensitive text matched against the workflow name (on each fetched page).
        limit: Max workflows to fetch (default 50, capped at 100).
        after: Optional pagination cursor from a previous call's `next_after`.

    Returns:
        Dict {count, workflows: [{id, name, isEnabled, objectTypeId, createdAt, updatedAt}], next_after}.
    """
    params: Dict = {"limit": max(1, min(int(limit), 100))}
    if after:
        params["after"] = after
    code, data = _guarded_call("GET", "/automation/v4/flows", params=params)
    if code != 200:
        raise RuntimeError(_hs_failure("Reading workflows", code, data, "workflows.all.read"))
    flows = [{"id": f.get("id"), "name": f.get("name"), "isEnabled": f.get("isEnabled"),
              "objectTypeId": f.get("objectTypeId"), "createdAt": f.get("createdAt"),
              "updatedAt": f.get("updatedAt")} for f in data.get("results", [])]
    if search:
        flows = [f for f in flows if search.lower() in (f.get("name") or "").lower()]
    return {"count": len(flows), "workflows": flows,
            "next_after": (data.get("paging") or {}).get("next", {}).get("after")}


@mcp.tool()
def create_workflow(template_flow_id: str, name: str, email_ids: Optional[List[str]] = None,
                    dry_run: bool = False) -> Dict:
    """
    Create a NEW HubSpot workflow by copying an existing one, always SWITCHED OFF.

    Never changes the template or any other workflow, and never switches a workflow on. A person
    checks the new workflow in HubSpot and switches it on there. The template must run in a
    straight line (no branches). If the template sends emails, email_ids must list the new
    emails, one per send step, in the order the workflow sends them; the copy then sends those
    emails instead of the template's. Run with dry_run=True first to see the steps.

    Args:
        template_flow_id: Id of the workflow to copy (from list_workflows).
        name: Name of the new workflow. Test workflows start with "ZZZ TEST".
        email_ids: HubSpot email ids for the send steps, in run order.
        dry_run: When True, build the copy and return its steps without creating anything.

    Returns:
        Dict {id, name, switched_off, edit_url, steps} (or {dry_run: true, name, steps} on a dry run).
    """
    name = _check_new_name(name)
    tid = _check_id(template_flow_id, _FLOW_ID_RE, "template_flow_id")
    code, tmpl = _guarded_call("GET", f"/automation/v4/flows/{tid}")
    if code != 200:
        raise RuntimeError(_hs_failure("Reading the template workflow", code, tmpl, "workflows.all.read"))
    body = {k: v for k, v in tmpl.items() if k not in _FW_STRIP}
    body["name"] = name
    body["isEnabled"] = False
    order = _flow_run_order(body)
    sends = [act for act in order if "content_id" in (act.get("fields") or {})]
    ids = [_check_id(i, _FLOW_ID_RE, "each email id") for i in (email_ids or [])]
    if sends and not ids:
        raise ValueError(f"the template sends {len(sends)} email(s), so email_ids must list the new emails. "
                         "A copy without them would send the template's existing emails.")
    if len(ids) != len(sends):
        raise ValueError(f"the template sends {len(sends)} email(s); email_ids lists {len(ids)}. "
                         "Pick a template with the same number of send steps, or change email_ids.")
    for act, eid in zip(sends, ids):
        act["fields"]["content_id"] = eid
    steps = [{"actionTypeId": a.get("actionTypeId"),
              **({"email_id": a["fields"]["content_id"]} if "content_id" in (a.get("fields") or {}) else {})}
             for a in order]
    if dry_run:
        return {"dry_run": True, "name": name, "template_flow_id": tid, "switched_off": True, "steps": steps}
    audit_log({"event": "create_workflow", "status": "attempt", "template_flow_id": tid, "name": name,
               "email_ids": ids})
    try:
        code, res = _guarded_call("POST", "/automation/v4/flows", body)
    except Exception as exc:
        audit_log({"event": "create_workflow", "status": "error", "template_flow_id": tid, "name": name,
                   "error": f"{type(exc).__name__}: {exc}"[:300],
                   "note": "HubSpot may have created the workflow; search for the name before retrying"})
        raise
    if code not in (200, 201) or not res.get("id"):
        audit_log({"event": "create_workflow", "status": "error", "template_flow_id": tid, "name": name,
                   "error": f"HTTP {code} {res.get('message', '')}"[:300]})
        raise RuntimeError(_hs_failure("Creating the workflow", code, res, "workflows.all.write"))
    fid = str(res["id"])
    try:
        code, back = _guarded_call("GET", f"/automation/v4/flows/{fid}")
    except Exception as exc:  # the workflow exists: record its id whatever happens here
        code, back = 0, {"message": f"{type(exc).__name__}: {exc}"[:200]}
    off = code == 200 and back.get("isEnabled") is False
    edit_url = f"https://app.hubspot.com/workflows/{get_portal_id()}/platform/flow/{fid}/edit"
    audit_log({"event": "create_workflow", "status": "ok" if off else "check_failed", "template_flow_id": tid,
               "new_id": fid, "name": name, "email_ids": ids, "switched_off": off})
    result = {"id": fid, "name": name, "switched_off": off, "edit_url": edit_url, "steps": steps}
    if not off:
        result["warning"] = ("HubSpot does not report this workflow as switched off. "
                             "Open it in HubSpot now and switch it off.")
    return result


# ---------------------------------------------------------------------------------------
# Pages, blog posts, lists and properties (task VND-14). Taken from the HubSpot builder
# (vendor-replacement-tools, hubspot_builder/hsb.py: page-manifest, page, page-edit, ab-variant,
# blog, list, property). Every page and post stays an unpublished draft; an existing page is
# changed only in its draft, so the live page stays as it is until a person publishes. Lists
# and properties are new objects only. All calls go through _guarded_call.
# ---------------------------------------------------------------------------------------
_PAGE_BASE = {"landing": "/cms/v3/pages/landing-pages", "site": "/cms/v3/pages/site-pages"}
_PAGE_FIELDS = ("layoutSections", "widgets", "htmlTitle", "metaDescription", "name")
_VOLATILE = {"updatedAt", "updated", "updatedById"}
_PAGE_ID_RE = re.compile(r"[0-9]{1,20}")
_PROP_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,99}")
_P_STYLE = 'style="line-height: 200%;"'
_SPAN = '<span style="color: #000000;">{}</span>'


def _inline_md(text: str) -> str:
    """Escape text, then apply **bold** and [label](url). HubSpot tokens stay as typed."""
    t = _html.escape(text, quote=False)
    t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)\s\"'<>]+)\)", r'<a href="\2">\1</a>', t)
    return t


def _render_md(md: str, style_paragraphs: bool = False) -> str:
    """Small Markdown subset: blank line = new paragraph, line break kept, '- ' = list, a
    one-line paragraph starting '## ', '### ' or '#### ' = heading. Raw HTML is not accepted: every
    character is escaped, so tags show as text (the builder's HTML pass-through is dropped, because
    a blocklist cannot make caller HTML safe in a draft a person later publishes)."""
    md = (md or "").strip("\n")
    out = []
    for block in re.split(r"\n\s*\n", md):
        lines = block.split("\n")
        h = re.match(r"(#{2,4}) (.+)$", lines[0])
        if h and len(lines) == 1:
            n = len(h.group(1))
            out.append(f"<h{n}>{_inline_md(h.group(2))}</h{n}>")
            continue
        if all(ln.startswith("- ") for ln in lines):
            out.append("<ul>" + "".join(f"<li>{_inline_md(ln[2:])}</li>" for ln in lines) + "</ul>")
            continue
        body = "<br>".join(_inline_md(ln) for ln in lines)
        out.append(f"<p {_P_STYLE}>{_SPAN.format(body)}</p>" if style_paragraphs else f"<p>{body}</p>")
    return "\n".join(out)


def _plain(htm, n: int = 70) -> str:
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", htm or ""))).strip()[:n]


def _filled(stored_html, new_html: str) -> bool:
    """True when the stored HTML holds the new HTML exactly, or all of its text."""
    if new_html.strip() and new_html.strip() in (stored_html or ""):
        return True
    want = re.sub(r"\s", "", _plain(new_html, 1_000_000))
    have = re.sub(r"\s", "", _plain(stored_html, 1_000_000))
    return bool(want) and want in have


def _page_slots(page: Dict) -> List[Tuple[str, str, str]]:
    """(key, kind, preview) for each rich-text and form module in the page layout."""
    found: List[Tuple[str, str, str]] = []

    def walk(node, key):
        if isinstance(node, dict):
            params = node.get("params")
            if isinstance(params, dict):
                if isinstance(params.get("html"), str):
                    found.append((key + "/params/html", "text", _plain(params["html"])))
                if isinstance(params.get("form"), dict):
                    found.append((key + "/params/form", "form", str(params["form"].get("form_id", ""))))
            for k, v in node.items():
                walk(v, f"{key}/{k}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{key}[{i}]")

    walk(page.get("layoutSections", {}), "layoutSections")
    walk(page.get("widgets", {}), "widgets")
    return found


def _key_path(key: str):
    root = "layoutSections" if key.startswith("layoutSections") else "widgets"
    parts = re.findall(r"/([^/\[]+)|\[(\d+)\]", key.split(root, 1)[1])
    return root, [p if p else int(i) for p, i in parts]


def _get_by_key(page: Dict, key: str):
    root, path = _key_path(key)
    node = page[root]
    for p in path:
        node = node[p]
    return node


def _set_by_key(page: Dict, key: str, value) -> None:
    root, path = _key_path(key)
    node = page[root]
    for p in path[:-1]:
        node = node[p]
    node[path[-1]] = value


def _check_slots(page: Dict, slots: Dict) -> None:
    """Check slot keys against the page, and every slot value, before anything is written."""
    known = {k for k, _, _ in _page_slots(page)}
    bad = [k for k in slots if k not in known]
    if bad:
        raise ValueError(f"slots {bad} are not on this page. Use get_page_slots to see its slots.")
    for key, value in slots.items():
        if key.endswith("/form"):
            _check_id(value, _FORM_ID_RE, "a form slot value (form id)")
        else:
            _render_md(str(value))


def _fill_slots(page: Dict, slots: Dict) -> None:
    _check_slots(page, slots)
    for key, value in slots.items():
        if key.endswith("/form"):
            fid = _check_id(value, _FORM_ID_RE, "a form slot value (form id)")
            form = dict(_get_by_key(page, key))
            form["form_id"] = fid
            _set_by_key(page, key, form)
        else:
            _set_by_key(page, key, _render_md(str(value)))


def _slots_ok(back: Dict, slots: Dict) -> bool:
    try:
        return all((str(_get_by_key(back, k).get("form_id")) == str(v)) if k.endswith("/form")
                   else _filled(_get_by_key(back, k), _render_md(str(v))) for k, v in slots.items())
    except (KeyError, IndexError, TypeError, AttributeError):
        return False


def _differs(a: Dict, b: Dict, skip=()) -> List[str]:
    return sorted(k for k in set(a) | set(b) if k not in skip and a.get(k) != b.get(k))


def _must_be_live(page: Dict, pid: str) -> None:
    """Editing a page's draft, or making an A/B variant, is allowed only on a published page with
    no scheduled publish: on a draft or scheduled page the new text could go live with no person
    publishing it."""
    state = page.get("currentState")
    if state != "PUBLISHED":
        raise ValueError(f"page {pid} is {state}. Only a published page's draft may be edited here, "
                         "because a draft or scheduled page could go live without a person publishing it.")
    pub = page.get("publishDate") or ""
    try:
        when = datetime.fromisoformat(pub.replace("Z", "+00:00")) if pub else None
    except ValueError:
        raise ValueError(f"page {pid} has a publish date this tool cannot read ({pub}).")
    if when and when > datetime.now(timezone.utc):
        raise ValueError(f"page {pid} has a publish date in the future ({pub}).")


def _page_base(page_type: str) -> str:
    if page_type not in _PAGE_BASE:
        raise ValueError("page_type must be 'landing' or 'site'")
    return _PAGE_BASE[page_type]


def _audited_write(event: str, info: Dict, fn):
    """Write an attempt line, run fn, and write an error line if it raises."""
    audit_log({"event": event, "status": "attempt", **info})
    try:
        return fn()
    except Exception as exc:
        audit_log({"event": event, "status": "error", **info, "error": f"{type(exc).__name__}: {exc}"[:300],
                   "note": "HubSpot may have made the item; search for it by name before retrying"})
        raise


def _page_url(pid: str) -> str:
    return f"https://app.hubspot.com/pages/{get_portal_id()}/editor/{pid}/content"


@mcp.tool()
def list_pages(search: Optional[str] = None, page_type: str = "landing", limit: int = 50,
               after: Optional[str] = None) -> Dict:
    """
    READ-ONLY. List HubSpot landing pages (page_type 'landing') or website pages ('site').

    Args:
        search: Optional text the page name must contain (HubSpot filters by name).
        page_type: 'landing' (default) or 'site'.
        limit: Max pages (default 50, capped at 100).
        after: Optional pagination cursor from a previous call's `next_after`.

    Returns:
        Dict {count, pages: [{id, name, state, slug, url, language, updatedAt}], next_after}.
    """
    base = _page_base(page_type)
    params: Dict = {"limit": max(1, min(int(limit), 100)), "archived": "false"}
    if search:
        params["name__icontains"] = search
    if after:
        params["after"] = after
    code, data = _guarded_call("GET", base, params=params)
    if code != 200:
        raise RuntimeError(_hs_failure("Reading pages", code, data, "content"))
    pages = [{"id": p.get("id"), "name": p.get("name"), "state": p.get("currentState"), "slug": p.get("slug"),
              "url": p.get("url"), "language": p.get("language"), "updatedAt": p.get("updatedAt")}
             for p in data.get("results", [])]
    return {"count": len(pages), "pages": pages,
            "next_after": (data.get("paging") or {}).get("next", {}).get("after")}


@mcp.tool()
def get_page_slots(page_id: str, page_type: str = "landing") -> Dict:
    """
    READ-ONLY. List a page's text and form slots, to fill with create_page_draft, edit_page_draft
    or create_ab_variant. Each slot key is used as written.

    Returns:
        Dict {id, name, state, template, slug, slots: [{key, kind ('text' or 'form'), preview}]}.
    """
    pid = _check_id(page_id, _PAGE_ID_RE, "page_id")
    code, p = _guarded_call("GET", f"{_page_base(page_type)}/{pid}")
    if code != 200:
        raise RuntimeError(_hs_failure(f"Reading page {pid}", code, p, "content"))
    return {"id": pid, "name": p.get("name"), "state": p.get("currentState"), "template": p.get("templatePath"),
            "slug": p.get("slug"), "slots": [{"key": k, "kind": kind, "preview": prev} for k, kind, prev in _page_slots(p)]}


@mcp.tool()
def create_page_draft(template_page_id: str, name: str, slots: Optional[Dict[str, str]] = None,
                      html_title: Optional[str] = None, slug: Optional[str] = None,
                      meta_description: Optional[str] = None, dry_run: bool = False) -> Dict:
    """
    Copy a landing page into a NEW UNPUBLISHED DRAFT and fill its slots. Nothing is published.

    Text slots take a small Markdown subset: a blank line starts a paragraph, **bold**,
    [label](https://...), lines starting '- ' make a list, '## ' a heading. HubSpot tokens such
    as {{ contact.firstname }} stay as written. A form slot takes a form id.

    Args:
        template_page_id: The landing page to copy (from list_pages).
        name: Internal name of the new page. Test pages start with "ZZZ TEST".
        slots: {slot key from get_page_slots: text or form id}.
        html_title, slug, meta_description: Optional page settings for the new draft.
        dry_run: When True, check the template and slots and create nothing.

    Returns:
        Dict {id, name, state, edit_url, checks}.
    """
    name = _check_new_name(name)
    src = _check_id(template_page_id, _PAGE_ID_RE, "template_page_id")
    slots = slots or {}
    code, tmpl = _guarded_call("GET", f"{_PAGE_BASE['landing']}/{src}")
    if code != 200:
        raise RuntimeError(_hs_failure(f"Reading page {src}", code, tmpl, "content"))
    _check_slots(tmpl, slots)
    if dry_run:
        return {"dry_run": True, "template_page_id": src, "name": name, "slots": list(slots)}
    info = {"template_page_id": src, "name": name}

    def run():
        code, clone = _guarded_call("POST", f"{_PAGE_BASE['landing']}/clone", {"id": src, "cloneName": name})
        if code not in (200, 201) or not clone.get("id"):
            raise RuntimeError(_hs_failure("Copying the page", code, clone, "content"))
        pid = str(clone["id"])
        audit_log({"event": "create_page_draft", "status": "copied", **info, "new_id": pid})
        code, page = _guarded_call("GET", f"{_PAGE_BASE['landing']}/{pid}")
        if code != 200 or page.get("currentState") != "DRAFT" or page.get("published"):
            raise RuntimeError(f"copy {pid} is {page.get('currentState')}, not an unpublished draft. "
                               f"Stopped; check it in HubSpot: {_page_url(pid)}")
        _fill_slots(page, slots)
        patch = {"name": name, "layoutSections": page.get("layoutSections", {}), "widgets": page.get("widgets", {})}
        for field, val in (("htmlTitle", html_title), ("slug", slug), ("metaDescription", meta_description)):
            if val is not None:
                patch[field] = val
        code, res = _guarded_call("PATCH", f"{_PAGE_BASE['landing']}/{pid}/draft", patch, writable_ids=frozenset({pid}),
                                  new_copy=True)
        if code != 200:
            raise RuntimeError(_hs_failure(f"Filling page {pid}", code, res, "content") + f" Page: {_page_url(pid)}")
        code, back = _guarded_call("GET", f"{_PAGE_BASE['landing']}/{pid}/draft")
        checks = {"unpublished draft": code == 200 and back.get("currentState") == "DRAFT" and not back.get("published"),
                  "title set": html_title is None or back.get("htmlTitle") == html_title,
                  "slots filled": code == 200 and _slots_ok(back, slots)}
        audit_log({"event": "create_page_draft", "status": "ok" if all(checks.values()) else "check_failed",
                   **info, "new_id": pid, "checks": checks})
        return {"id": pid, "name": name, "state": back.get("currentState"), "edit_url": _page_url(pid), "checks": checks}

    return _audited_write("create_page_draft", info, run)


@mcp.tool()
def edit_page_draft(page_id: str, slots: Dict[str, str], page_type: str = "landing",
                    html_title: Optional[str] = None, meta_description: Optional[str] = None,
                    dry_run: bool = False) -> Dict:
    """
    Fill the DRAFT of an existing published page. The live page stays as it is until a person
    publishes the draft in HubSpot. Stops if the page is not published, has a scheduled publish,
    or its draft already holds unpublished changes (someone else's work). Never changes the
    page's address.

    Args:
        page_id: The page (from list_pages).
        slots: {slot key from get_page_slots: text or form id}.
        page_type: 'landing' (default) or 'site'.
        html_title, meta_description: Optional new values in the draft.
        dry_run: When True, run every check and change nothing.

    Returns:
        Dict {id, name, edit_url, checks, undo}.
    """
    pid = _check_id(page_id, _PAGE_ID_RE, "page_id")
    base = _page_base(page_type)
    if not slots and html_title is None and meta_description is None:
        raise ValueError("nothing to change: give slots, html_title or meta_description")
    code, live = _guarded_call("GET", f"{base}/{pid}")
    code2, draft = _guarded_call("GET", f"{base}/{pid}/draft")
    if code != 200 or code2 != 200:
        raise RuntimeError(_hs_failure(f"Reading page {pid}", code if code != 200 else code2,
                                       live if code != 200 else draft, "content"))
    _must_be_live(live, pid)
    # HubSpot gives a published page's draft its own timestamps, so those never count as pending work.
    pending = _differs(live, draft, _VOLATILE)
    if pending:
        raise ValueError(f"page {pid} already has unpublished changes in {pending}. Someone may be editing it. "
                         "A person checks it in HubSpot and publishes or discards those changes first.")
    _check_slots(draft, slots)
    if dry_run:
        return {"dry_run": True, "id": pid, "name": live.get("name"), "slots": list(slots), "pending_changes": "none"}
    info = {"page_id": pid, "page_type": page_type, "name": live.get("name")}

    def run():
        c3, draft_now = _guarded_call("GET", f"{base}/{pid}/draft")
        if c3 != 200 or _differs(draft, draft_now, _VOLATILE):
            raise RuntimeError(f"the draft of page {pid} changed while this edit was being prepared. Nothing was "
                               "written. Someone may be editing it; check in HubSpot and try again later.")
        _fill_slots(draft, slots)
        patch = {"layoutSections": draft.get("layoutSections", {}), "widgets": draft.get("widgets", {})}
        if html_title is not None:
            patch["htmlTitle"] = html_title
        if meta_description is not None:
            patch["metaDescription"] = meta_description
        code, res = _guarded_call("PATCH", f"{base}/{pid}/draft", patch, writable_ids=frozenset({pid}))
        if code != 200:
            raise RuntimeError(_hs_failure(f"Filling the draft of page {pid}", code, res, "content"))
        c1, back = _guarded_call("GET", f"{base}/{pid}/draft")
        c2, live2 = _guarded_call("GET", f"{base}/{pid}")
        checks = {"live page unchanged": c2 == 200 and not _differs(live, live2, _VOLATILE),
                  "title set": html_title is None or back.get("htmlTitle") == html_title,
                  "slots filled": c1 == 200 and _slots_ok(back, slots)}
        audit_log({"event": "edit_page_draft", "status": "ok" if all(checks.values()) else "check_failed",
                   **info, "slots": list(slots), "checks": checks})
        return {"id": pid, "name": live.get("name"), "edit_url": _page_url(pid), "checks": checks,
                "undo": "In the HubSpot page editor, a person chooses 'Reset to live version'."}

    return _audited_write("edit_page_draft", info, run)


@mcp.tool()
def create_ab_variant(page_id: str, variation_name: str, slots: Optional[Dict[str, str]] = None,
                      page_type: str = "landing", live_page_enters_test_mode_agreed: bool = False,
                      dry_run: bool = False) -> Dict:
    """
    Make the B page of an A/B test as an UNPUBLISHED DRAFT, and fill its slots. The test starts
    only when a person publishes the variant in HubSpot.

    Making a variant puts the live page into A/B test mode at once, until a person ends the test
    in HubSpot. So the person must agree to that in the chat first, and
    live_page_enters_test_mode_agreed must be True. Run with dry_run=True first.

    Returns:
        Dict {id, variation_name, page_id, edit_url, checks}.
    """
    pid = _check_id(page_id, _PAGE_ID_RE, "page_id")
    vname = _check_new_name(variation_name)
    base = _page_base(page_type)
    slots = slots or {}
    code, live = _guarded_call("GET", f"{base}/{pid}")
    if code != 200:
        raise RuntimeError(_hs_failure(f"Reading page {pid}", code, live, "content"))
    _must_be_live(live, pid)
    _check_slots(live, slots)
    if dry_run:
        return {"dry_run": True, "page_id": pid, "page_name": live.get("name"), "variation_name": vname,
                "slots": list(slots), "note": "Making the variant puts the live page into A/B test mode."}
    if live_page_enters_test_mode_agreed is not True:
        raise ValueError("making a variant puts the live page into A/B test mode until a person ends the test. "
                         "Ask the person; if they agree, call again with live_page_enters_test_mode_agreed true.")
    info = {"page_id": pid, "page_type": page_type, "variation_name": vname}

    def run():
        code, var = _guarded_call("POST", f"{base}/ab-test/create-variation", {"contentId": pid, "variationName": vname})
        if code not in (200, 201) or not var.get("id"):
            raise RuntimeError(_hs_failure("Making the variant", code, var, "content"))
        vid = str(var["id"])
        audit_log({"event": "create_ab_variant", "status": "created", **info, "new_id": vid})
        code, page = _guarded_call("GET", f"{base}/{vid}/draft")
        if code != 200:
            raise RuntimeError(f"variant {vid} was made but cannot be read ({code}). Check it in HubSpot: {_page_url(vid)}")
        if slots:
            try:
                _fill_slots(page, slots)
            except ValueError as exc:
                raise RuntimeError(f"variant {vid} was made, but {exc} The live page is now in A/B test mode. "
                                   f"A person fills the variant or ends the test in HubSpot: {_page_url(vid)}") from exc
            code, res = _guarded_call("PATCH", f"{base}/{vid}/draft",
                                      {"layoutSections": page.get("layoutSections", {}), "widgets": page.get("widgets", {})},
                                      writable_ids=frozenset({vid}))
            if code != 200:
                raise RuntimeError(_hs_failure(f"Filling variant {vid}", code, res, "content") + f" Variant: {_page_url(vid)}")
        c1, back = _guarded_call("GET", f"{base}/{vid}/draft")
        c2, live2 = _guarded_call("GET", f"{base}/{pid}")
        checks = {"variant unpublished": c1 == 200 and back.get("currentState") != "PUBLISHED",
                  "original page content unchanged": c2 == 200 and all(live2.get(f) == live.get(f) for f in _PAGE_FIELDS),
                  "slots filled": c1 == 200 and _slots_ok(back, slots)}
        audit_log({"event": "create_ab_variant", "status": "ok" if all(checks.values()) else "check_failed",
                   **info, "new_id": vid, "checks": checks})
        return {"id": vid, "variation_name": vname, "page_id": pid, "edit_url": _page_url(vid), "checks": checks,
                "note": "The test starts only when a person publishes the variant. To stop, a person ends the test in HubSpot."}

    return _audited_write("create_ab_variant", info, run)


@mcp.tool()
def list_blog_posts(search: Optional[str] = None, limit: int = 50, after: Optional[str] = None) -> Dict:
    """
    READ-ONLY. List HubSpot blog posts, to pick one to copy with create_blog_draft.

    Returns:
        Dict {count, posts: [{id, name, state, blog_id, language, url, publishDate}], next_after}.
    """
    params: Dict = {"limit": max(1, min(int(limit), 100)), "archived": "false"}
    if search:
        params["name__icontains"] = search
    if after:
        params["after"] = after
    code, data = _guarded_call("GET", "/cms/v3/blogs/posts", params=params)
    if code != 200:
        raise RuntimeError(_hs_failure("Reading blog posts", code, data, "content"))
    posts = [{"id": p.get("id"), "name": p.get("name"), "state": p.get("state") or p.get("currentState"),
              "blog_id": p.get("contentGroupId"), "language": p.get("language"), "url": p.get("url"),
              "publishDate": p.get("publishDate")} for p in data.get("results", [])]
    return {"count": len(posts), "posts": posts,
            "next_after": (data.get("paging") or {}).get("next", {}).get("after")}


@mcp.tool()
def create_blog_draft(template_post_id: str, name: str, body: str, html_title: Optional[str] = None,
                      slug: Optional[str] = None, meta_description: Optional[str] = None,
                      post_summary: Optional[str] = None, dry_run: bool = False) -> Dict:
    """
    Copy a blog post into a NEW UNPUBLISHED DRAFT, so its blog, author and layout are kept, and
    write the new article into it. Nothing is published.

    Args:
        template_post_id: The post to copy (from list_blog_posts).
        name: Title of the new post. Test posts start with "ZZZ TEST".
        body: The article, in the small Markdown subset (see create_page_draft). HTML is shown as text.
        html_title, slug, meta_description, post_summary: Optional settings for the draft.
        dry_run: When True, return the rendered body and create nothing.

    Returns:
        Dict {id, name, state, edit_url, checks}.
    """
    name = _check_new_name(name)
    src = _check_id(template_post_id, _PAGE_ID_RE, "template_post_id")
    html_body = _render_md(body or "")
    if not _plain(html_body):
        raise ValueError("body is empty")
    if dry_run:
        return {"dry_run": True, "template_post_id": src, "name": name, "body_html": html_body[:3000]}
    info = {"template_post_id": src, "name": name}

    def run():
        code, clone = _guarded_call("POST", "/cms/v3/blogs/posts/clone", {"id": src, "cloneName": name})
        if code not in (200, 201) or not clone.get("id"):
            raise RuntimeError(_hs_failure("Copying the post", code, clone, "content"))
        bid = str(clone["id"])
        url = f"https://app.hubspot.com/blog/{get_portal_id()}/editor/{bid}/content"
        audit_log({"event": "create_blog_draft", "status": "copied", **info, "new_id": bid})
        code, post = _guarded_call("GET", f"/cms/v3/blogs/posts/{bid}")
        state = post.get("state") or post.get("currentState")
        if code != 200 or post.get("currentlyPublished") or state != "DRAFT":
            raise RuntimeError(f"copy {bid} is not an unpublished draft ({post.get('state')}). "
                               f"Stopped; a person checks it in HubSpot now: {url}")
        patch = {"name": name, "postBody": html_body, "htmlTitle": html_title if html_title is not None else name}
        for field, val in (("slug", slug), ("metaDescription", meta_description), ("postSummary", post_summary)):
            if val is not None:
                patch[field] = val
        code, res = _guarded_call("PATCH", f"/cms/v3/blogs/posts/{bid}/draft", patch, writable_ids=frozenset({bid}),
                                  new_copy=True)
        if code != 200:
            raise RuntimeError(_hs_failure(f"Filling post {bid}", code, res, "content") + f" Post: {url}")
        code, back = _guarded_call("GET", f"/cms/v3/blogs/posts/{bid}/draft")
        checks = {"unpublished draft": code == 200 and not back.get("currentlyPublished")
                  and (back.get("state") or back.get("currentState")) == "DRAFT",
                  "title set": back.get("htmlTitle") == patch["htmlTitle"],
                  "body filled": _filled(back.get("postBody"), html_body)}
        audit_log({"event": "create_blog_draft", "status": "ok" if all(checks.values()) else "check_failed",
                   **info, "new_id": bid, "checks": checks})
        return {"id": bid, "name": name, "state": back.get("state"), "edit_url": url, "checks": checks}

    return _audited_write("create_blog_draft", info, run)


@mcp.tool()
def find_lists(search: str, limit: int = 20) -> Dict:
    """
    READ-ONLY. Find HubSpot lists (segments) by name, to copy with copy_list.

    Returns:
        Dict {count, lists: [{listId, name, objectTypeId, processingType, size}]}.
    """
    body = {"query": search or "", "count": max(1, min(int(limit), 100)), "offset": 0}
    code, data = _guarded_call("POST", "/crm/v3/lists/search", body)
    if code != 200:
        raise RuntimeError(_hs_failure("Searching lists", code, data, "crm.lists.read"))
    lists = [{"listId": x.get("listId"), "name": x.get("name"), "objectTypeId": x.get("objectTypeId"),
              "processingType": x.get("processingType"),
              "size": (x.get("additionalProperties") or {}).get("hs_list_size")} for x in data.get("lists", [])]
    return {"count": len(lists), "lists": lists}


@mcp.tool()
def copy_list(template_list_id: str, name: str, replace: Optional[Dict[str, str]] = None,
              dry_run: bool = False) -> Dict:
    """
    Copy a list (segment) under a new name, with filter values replaced, for example new dates.
    The template list is never changed. Run with dry_run=True first: it shows the filters, so
    you can see how values are stored (dates are often epoch milliseconds).

    Args:
        template_list_id: The list to copy (from find_lists).
        name: Name of the new list. Test lists start with "ZZZ TEST".
        replace: {old value: new value}. Each old text is replaced wherever it appears in the
            filters (values, and also property names or operators if it matches them), so use a
            distinctive value such as a date. A whole number matches only exactly. Every old value
            must be found; an empty old value is refused.
        dry_run: When True, return the new filters and create nothing.

    HubSpot's API cannot create some filters that HubSpot's own screens make, such as a relative
    date range ("in the last 365 days") that leaves out the end day. Such a list is refused before
    any call; a person duplicates it in HubSpot instead (tested 4 Dec 2026).

    Returns:
        Dict {listId, name, edit_url, replaced}.
    """
    name = _check_new_name(name)
    lid = _check_id(template_list_id, _PAGE_ID_RE, "template_list_id")
    replace = {str(k): str(v) for k, v in (replace or {}).items()}
    if any(not k for k in replace):
        raise ValueError("an empty old value would replace every text in the filters")
    code, res = _guarded_call("GET", f"/crm/v3/lists/{lid}", params={"includeFilters": "true"})
    if code != 200:
        raise RuntimeError(_hs_failure(f"Reading list {lid}", code, res, "crm.lists.read"))
    tmpl = res.get("list", res)
    found: Dict[str, int] = {}

    def swap(node):
        if isinstance(node, dict):
            return {k: swap(v) for k, v in node.items()}
        if isinstance(node, list):
            return [swap(v) for v in node]
        for old, new in replace.items():
            if isinstance(node, str) and old in node:
                found[old] = found.get(old, 0) + 1
                node = node.replace(old, new)
            elif isinstance(node, (int, float)) and not isinstance(node, bool) and str(node) == old:
                found[old] = found.get(old, 0) + 1
                node = type(node)(new)
        return node

    new_branch = swap(tmpl.get("filterBranch"))
    exclusive_ends: List[Dict] = []

    def find_exclusive(node):
        if isinstance(node, dict):
            if node.get("upperBoundEndpointBehavior") == "EXCLUSIVE":
                exclusive_ends.append(node)
            for v in node.values():
                find_exclusive(v)
        elif isinstance(node, list):
            for v in node:
                find_exclusive(v)

    find_exclusive(new_branch)
    if exclusive_ends:
        raise ValueError(f"the template has {len(exclusive_ends)} relative date-range filter(s) that HubSpot's API "
                         "cannot create. A person duplicates this list in HubSpot (Lists, the list's Actions menu, "
                         "Clone) and changes the values there.")
    missing = [o for o in replace if o not in found]
    if missing:
        raise ValueError(f"{missing} not found in the template list's filter values. Run with dry_run true to see "
                         "the filters; dates are often stored as epoch milliseconds.")
    body = {"name": name, "objectTypeId": tmpl.get("objectTypeId"), "processingType": tmpl.get("processingType")}
    if tmpl.get("filterBranch"):
        body["filterBranch"] = new_branch
    if dry_run:
        return {"dry_run": True, "template_list_id": lid, "name": name, "processingType": body["processingType"],
                "filters": json.dumps(body.get("filterBranch"), ensure_ascii=False)[:4000], "replaced": found}
    info = {"template_list_id": lid, "name": name, "replace": replace}

    def run():
        code, out = _guarded_call("POST", "/crm/v3/lists", body)
        if code not in (200, 201):
            raise RuntimeError(_hs_failure("Creating the list", code, out, "crm.lists.write"))
        new_id = out.get("list", out).get("listId")
        if not new_id:
            raise RuntimeError(f"HubSpot answered {code} but gave no list id; search for '{name}' in HubSpot.")
        new_id = str(new_id)
        audit_log({"event": "copy_list", "status": "ok", **info, "new_id": new_id})
        return {"listId": new_id, "name": name, "replaced": found,
                "edit_url": f"https://app.hubspot.com/contacts/{get_portal_id()}/objectLists/{new_id}"}

    return _audited_write("copy_list", info, run)


@mcp.tool()
def create_properties(object_type: str, properties: List[Dict], dry_run: bool = False) -> Dict:
    """
    Create NEW CRM properties (fields) on contacts, companies, deals or tickets. A new property is
    empty, so no record changes. Never changes or archives an existing property. Calculated and
    rollup properties are refused, because they fill records at once.

    Args:
        object_type: 'contacts', 'companies', 'deals' or 'tickets'.
        properties: HubSpot property definitions, each with name (lower case, digits and _),
            label, type, fieldType and groupName (and options for a dropdown).
        dry_run: When True, check everything and create nothing.

    Returns:
        Dict {object_type, created: [names], edit_url}.
    """
    if object_type not in ("contacts", "companies", "deals", "tickets"):
        raise ValueError("object_type must be contacts, companies, deals or tickets")
    if not properties:
        raise ValueError("properties is empty")
    for prop in properties:
        if not isinstance(prop, dict) or not _PROP_NAME_RE.fullmatch(str(prop.get("name", ""))):
            raise ValueError("each property needs a name of lower-case letters, digits and _")
        extra = sorted(set(prop) - _PROPERTY_KEYS)
        if extra:
            raise ValueError(f"a property may only set {sorted(_PROPERTY_KEYS)}; not allowed: {extra}")
        ft = str(prop.get("fieldType", "")) + str(prop.get("type", ""))
        if re.search(r"calculation|rollup", ft, re.I):
            raise ValueError(f"{prop['name']} is a calculated or rollup property; a person creates those in HubSpot")
    code, cur = _guarded_call("GET", f"/crm/v3/properties/{object_type}")
    if code != 200:
        raise RuntimeError(_hs_failure(f"Reading {object_type} properties", code, cur,
                                       f"crm.schemas.{object_type}.read"))
    have = {x.get("name") for x in cur.get("results", [])}
    clash = [p["name"] for p in properties if p["name"] in have]
    if clash:
        raise ValueError(f"{clash} already exist. This tool only creates new properties.")
    if dry_run:
        return {"dry_run": True, "object_type": object_type, "would_create": [p["name"] for p in properties]}
    created = []
    for prop in properties:
        info = {"object_type": object_type, "name": prop["name"]}

        def run(prop=prop):
            code, res = _guarded_call("POST", f"/crm/v3/properties/{object_type}", prop)
            if code not in (200, 201):
                raise RuntimeError(_hs_failure(f"Creating property {prop['name']}", code, res,
                                               f"crm.schemas.{object_type}.write")
                                   + (f" Created before this one: {created}" if created else ""))
            audit_log({"event": "create_property", "status": "ok", **info})
            return prop["name"]

        created.append(_audited_write("create_property", info, run))
    return {"object_type": object_type, "created": created,
            "edit_url": f"https://app.hubspot.com/property-settings/{get_portal_id()}/properties?type={object_type}"}


def main():
    """Main entry point"""
    load_config()

    transport = os.environ.get("HUBSPOT_EMAIL_MCP_TRANSPORT", "stdio")
    logger.info(f"Starting hubspot-email MCP (transport={transport}, oauth={'yes' if _SERVER_URL else 'no'})")

    if transport == "streamable-http":
        import uvicorn
        host = os.environ.get("FASTMCP_HOST", "0.0.0.0")
        port = int(os.environ.get("PORT", os.environ.get("FASTMCP_PORT", "8000")))
        uvicorn.run(mcp.streamable_http_app(), host=host, port=port)
    else:
        mcp.run(transport=transport)


if __name__ == "__main__":
    main()
