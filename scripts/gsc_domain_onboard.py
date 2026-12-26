#!/usr/bin/env python3
"""
gsc_domain_onboard.py — Idempotent Cloudflare DNS + Google Site Verification + GSC Onboarding CLI.

Responsibility:
  Automates end-to-end domain onboarding for Cloudflare Pages / Workers / indie sites
  using pure HTTPS/REST (`requests` + `google-auth` + Python stdlib, zero heavy SDKs):
    1. Ensure Cloudflare Zone exists (and optionally attach a Cloudflare Pages custom domain;
       intentionally NEVER creates raw VPS A records that conflict with CF Pages/Workers).
    2. Request a Google Site Verification DNS_TXT token (`INET_DOMAIN`).
    3. Idempotently write the `google-site-verification=...` TXT record in Cloudflare
       (proxy-free by default, matching Cloudflare no-proxy hygiene).
    4. Pre-check public DNS propagation via DoH (1.1.1.1 / 8.8.8.8) and verify ownership
       via Google Site Verification API with backoff retries.
    5. Automatically grant verified Owner permission to the local `claude-seo` Service
       Account (`webResource.update`) so GitHub Actions SEO weekly reports & health
       monitors gain GSC access with zero manual UI clicks.
    6. Add `sc-domain:<domain>` to Google Search Console, submit `/sitemap.xml`, and
       atomically upsert the GSC mapping into `~/.config/claude-seo/google-api.json`.

Subcommands:
  check     Read-only check of Cloudflare token, Google OAuth/SA credentials, Site Verification API,
            and Search Console API readiness.
  auth      One-time browser OAuth 2.0 (PKCE loopback) login saving standard JSON credentials to
            `~/.config/site-ops/google-gsc-oauth.json` (`chmod 600`; never uses pickle).
            Automatically reuses `client_id` / `client_secret` from `--client-secrets` or
            `~/.config/site-ops/google-ads.json`'s `token_file`.
  status    Read-only inspection of a domain's Cloudflare zone, TXT records, public DoH visibility,
            Google Site Verification owners, GSC property, and submitted sitemaps.
  onboard   Idempotent 6-step domain onboarding (**dry-run by default**; pass `--apply` to mutate).

Safety guardrails:
  - Dry-run by default on `onboard` (only `--apply` writes Cloudflare DNS, Google verification,
    GSC properties/sitemaps, or local `google-api.json`).
  - Cloudflare requests disable HTTP(S)_PROXY env vars by default (`trust_env=False`).
  - Never prints raw API tokens, OAuth secrets, or refresh tokens.
  - Strictly additive: never deletes Cloudflare zones, DNS records, GSC properties, or owners.

Exit codes:
  0 = ok
  1 = API/runtime error or verification timeout
  2 = invalid arguments / missing or placeholder config
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import re
import secrets
import socketserver
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ga4_ops_query import (  # noqa: E402
    DEFAULT_CLAUDE_SEO_CONFIG,
    ConfigError,
    _is_usable_credential_json,
    load_credential_info,
    normalize_domain,
)

CF_API_BASE = "https://api.cloudflare.com/client/v4"
SV_API_BASE = "https://www.googleapis.com/siteVerification/v1"
GSC_API_BASE = "https://www.googleapis.com/webmasters/v3"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

# Correct Google OAuth scopes (Site Verification + Search Console read/write)
GSC_ONBOARD_SCOPES = [
    "https://www.googleapis.com/auth/siteverification",
    "https://www.googleapis.com/auth/webmasters",
]

DEFAULT_CF_CONFIG = Path.home() / ".config" / "site-ops" / "cloudflare.json"
DEFAULT_GSC_OAUTH_TOKEN = Path.home() / ".config" / "site-ops" / "google-gsc-oauth.json"
DEFAULT_GOOGLE_ADS_CONFIG = Path.home() / ".config" / "site-ops" / "google-ads.json"
DEFAULT_CLIENT_SECRETS = Path.home() / ".config" / "site-ops" / "client_secrets.json"

DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PLACEHOLDER_HINTS = ("替换", "YOUR_", "PLACEHOLDER", "CHANGEME", "<")


class ApiError(Exception):
    """Raised on non-2xx Cloudflare or Google REST API responses."""

    def __init__(self, provider: str, status_code: int, message: str, raw: Any = None):
        super().__init__(f"[{provider}] HTTP {status_code}: {message}")
        self.provider = provider
        self.status_code = status_code
        self.message = message
        self.raw = raw


# ──────────────────────────────────────────────
# Config & Credentials Loading (Zero Secret Leaks)
# ──────────────────────────────────────────────

def _validate_cf_token(token: str, source: str) -> str:
    t = token.strip()
    if not t:
        raise ConfigError(f"Cloudflare api_token 为空（来源：{source}）")
    if not t.isascii() or any(h in t.upper() for h in ("YOUR_", "PLACEHOLDER", "CHANGEME")) or any(h in t for h in ("替换", "<", ">")):
        raise ConfigError(
            f"Cloudflare api_token 仍为占位文案或包含非法非 ASCII 字符（来源：{source}）。"
            "请在 Cloudflare My Profile → API Tokens 创建含 Zone:Edit + DNS:Edit 权限的 Token 并填入。"
        )
    return t


def load_cloudflare_config(cf_config_path: str | None = None) -> dict[str, str]:
    """Load Cloudflare API token & optional account_id from env or ~/.config/site-ops/cloudflare.json."""
    env_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    env_account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()

    path = Path(cf_config_path).expanduser() if cf_config_path else DEFAULT_CF_CONFIG
    file_data: dict[str, Any] = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Cloudflare 配置文件 JSON 解析失败 ({path}): {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"Cloudflare 配置文件顶层必须是 JSON 对象: {path}")
        file_data = raw
    elif cf_config_path:
        raise ConfigError(f"指定的 Cloudflare 配置文件不存在: {path}")

    if env_token:
        token = _validate_cf_token(env_token, "env:CLOUDFLARE_API_TOKEN")
        src = "env:CLOUDFLARE_API_TOKEN"
    elif file_data.get("api_token"):
        token = _validate_cf_token(str(file_data["api_token"]), str(path))
        src = str(path)
    else:
        raise ConfigError(
            f"未找到 Cloudflare API Token。请创建 {DEFAULT_CF_CONFIG}（参考 seo-infra/cloudflare.example.json）"
            "或设置环境变量 CLOUDFLARE_API_TOKEN。"
        )

    account_id = env_account or str(file_data.get("account_id") or "").strip()
    if account_id and (not account_id.isascii() or "YOUR_" in account_id.upper() or "替换" in account_id):
        account_id = ""
    return {"api_token": token, "account_id": account_id, "source": src}


def discover_service_account_email(
    claude_seo_path: Path = DEFAULT_CLAUDE_SEO_CONFIG,
    sa_file: str | None = None,
) -> str | None:
    """Auto-discover the client_email of the configured seo-infra Service Account (non-secret)."""
    try:
        candidates: list[Path] = []
        if sa_file:
            candidates.append(Path(sa_file).expanduser())
        if claude_seo_path.exists():
            cfg = json.loads(claude_seo_path.read_text(encoding="utf-8"))
            sa_p = cfg.get("service_account_path") or cfg.get("service_account_file")
            if isinstance(sa_p, str) and sa_p.strip():
                candidates.append(Path(sa_p).expanduser())
        for p in candidates:
            if p.exists() and p.is_file():
                info = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(info, dict) and info.get("type") == "service_account" and info.get("client_email"):
                    return str(info["client_email"]).strip()
    except Exception:
        return None
    return None


def discover_oauth_client_config(
    *,
    client_secrets_path: str | None = None,
    google_ads_config_path: Path = DEFAULT_GOOGLE_ADS_CONFIG,
) -> tuple[dict[str, str], str]:
    """
    Find OAuth 2.0 desktop client_id + client_secret from:
      1. --client-secrets CLI arg (Google Console downloaded JSON: installed/web or flat dict)
      2. ~/.config/site-ops/client_secrets.json
      3. Existing token_file referenced in ~/.config/site-ops/google-ads.json (zero extra GCP setup!)
    """
    candidates: list[tuple[Path, str]] = []
    if client_secrets_path:
        candidates.append((Path(client_secrets_path).expanduser(), f"--client-secrets:{client_secrets_path}"))
    candidates.append((DEFAULT_CLIENT_SECRETS, str(DEFAULT_CLIENT_SECRETS)))

    if google_ads_config_path.exists():
        try:
            gads = json.loads(google_ads_config_path.read_text(encoding="utf-8"))
            if isinstance(gads, dict):
                cs_f = gads.get("client_secrets_file")
                if isinstance(cs_f, str) and cs_f.strip():
                    candidates.append((Path(cs_f).expanduser(), f"google-ads.json:client_secrets_file"))
                tk_f = gads.get("token_file")
                if isinstance(tk_f, str) and tk_f.strip():
                    candidates.append((Path(tk_f).expanduser(), f"google-ads.json:token_file"))
        except Exception:
            pass

    for path, label in candidates:
        if not path.exists() or not path.is_file():
            if label.startswith("--client-secrets:"):
                raise ConfigError(f"指定的 client_secrets 文件不存在: {path}")
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"OAuth 配置文件 JSON 解析失败 ({path}): {exc}") from exc
        if not isinstance(data, dict):
            continue
        block = data.get("installed") or data.get("web") or data
        if isinstance(block, dict) and block.get("client_id") and block.get("client_secret"):
            return (
                {
                    "client_id": str(block["client_id"]).strip(),
                    "client_secret": str(block["client_secret"]).strip(),
                    "token_uri": str(block.get("token_uri") or GOOGLE_TOKEN_URL).strip(),
                },
                label,
            )

    raise ConfigError(
        "未找到 Google OAuth 桌面端客户端配置（client_id / client_secret）。\n"
        "请通过 --client-secrets /path/to/client_secret.json 指定，或确认 ~/.config/site-ops/google-ads.json 中的 token_file 可用。"
    )


def _atomic_write_json(path: Path, data: dict[str, Any], *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)
    if mode is not None:
        os.chmod(path, mode)


def run_interactive_oauth_login(
    *,
    client_cfg: dict[str, str],
    output_path: Path,
    no_browser: bool = False,
    timeout_seconds: int = 180,
) -> Path:
    """Zero-extra-dependency PKCE loopback OAuth 2.0 flow saving standard authorized_user JSON (chmod 600)."""
    import requests

    state = secrets.token_urlsafe(24)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")

    result: dict[str, str] = {}

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if "error" in qs:
                result["error"] = qs["error"][0]
                body = "Authorization failed or denied. You may close this window."
            elif qs.get("state", [""])[0] != state:
                result["error"] = "state_mismatch"
                body = "State mismatch. Please retry."
            elif "code" in qs:
                result["code"] = qs["code"][0]
                body = "Google Site Verification + Search Console authorization succeeded! You may close this tab."
            else:
                result["error"] = "missing_code"
                body = "Missing authorization code."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with socketserver.TCPServer(("127.0.0.1", 0), CallbackHandler) as httpd:
        port = httpd.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}"
        auth_params = {
            "client_id": client_cfg["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(GSC_ONBOARD_SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        auth_url = f"{GOOGLE_AUTH_URL}?{urlencode(auth_params)}"
        print("请在浏览器中使用你的 GSC 主 Google 账号完成一次性授权：", file=sys.stderr)
        print(f"  {auth_url}", file=sys.stderr)
        if not no_browser:
            webbrowser.open(auth_url)

        httpd.timeout = 1.0
        deadline = time.monotonic() + timeout_seconds
        while not result and time.monotonic() < deadline:
            httpd.handle_request()

    if "error" in result:
        raise ConfigError(f"OAuth 授权失败: {result['error']}")
    if "code" not in result:
        raise ConfigError(f"OAuth 授权超时（{timeout_seconds}s 内未收到回调）")

    resp = requests.post(
        client_cfg["token_uri"],
        data={
            "client_id": client_cfg["client_id"],
            "client_secret": client_cfg["client_secret"],
            "code": result["code"],
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
        timeout=30,
    )
    if not resp.ok:
        raise ApiError("GoogleOAuth", resp.status_code, resp.text[:300])

    tok = resp.json()
    refresh_token = str(tok.get("refresh_token") or "").strip()
    if not refresh_token:
        raise ConfigError("Google 未返回 refresh_token，请重试并在同意页面确认授权。")

    saved = {
        "type": "authorized_user",
        "client_id": client_cfg["client_id"],
        "client_secret": client_cfg["client_secret"],
        "refresh_token": refresh_token,
        "token_uri": client_cfg["token_uri"],
        "scopes": list(GSC_ONBOARD_SCOPES),
    }
    _atomic_write_json(output_path, saved, mode=0o600)
    return output_path


def load_google_credentials(
    *,
    oauth_token_path: str | None = None,
    sa_file: str | None = None,
    use_sa: bool = False,
) -> tuple[dict[str, Any], str, str]:
    """
    Load Google credentials for Site Verification + Search Console.
    Returns (cred_info, source_label, auth_mode['oauth'|'service_account']).
    """
    if not use_sa:
        env_tok = os.environ.get("GSC_OAUTH_TOKEN_FILE", "").strip()
        tok_path = Path(oauth_token_path or env_tok or str(DEFAULT_GSC_OAUTH_TOKEN)).expanduser()
        if tok_path.exists() and tok_path.is_file():
            try:
                data = json.loads(tok_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise ConfigError(f"Google OAuth Token JSON 解析失败 ({tok_path}): {exc}") from exc
            if isinstance(data, dict) and data.get("refresh_token") and data.get("client_id") and data.get("client_secret"):
                data = dict(data)
                data.setdefault("type", "authorized_user")
                return data, str(tok_path), "oauth"
            raise ConfigError(f"OAuth Token 文件缺少必要字段 (client_id/client_secret/refresh_token): {tok_path}")
        if oauth_token_path:
            raise ConfigError(f"指定的 OAuth Token 文件不存在: {tok_path}")
        raise ConfigError(
            f"未找到 GSC 个人 OAuth Token: {DEFAULT_GSC_OAUTH_TOKEN}\n"
            "请先运行一次浏览器授权（复用现有 OAuth Client，约 10 秒）：\n"
            "  python3 scripts/gsc_domain_onboard.py auth\n"
            "（或显式加 --use-sa 改用 Service Account，但不推荐，因为验证后的域名不会自动出现在个人 GSC 面板。）"
        )

    info, label = load_credential_info(sa_file=sa_file)
    if not _is_usable_credential_json(info):
        raise ConfigError(f"凭据格式非法: {label}")
    mode = "oauth" if info.get("type") == "authorized_user" else "service_account"
    return info, label, mode


def build_google_access_token(cred_info: dict[str, Any], *, no_proxy: bool = False) -> str:
    try:
        from google.auth.transport.requests import Request
        from google.oauth2 import credentials as oauth_creds
        from google.oauth2 import service_account
        import requests
    except ImportError as exc:
        raise ConfigError(f"缺少 Python 依赖 ({exc})。请安装: pip install google-auth requests") from exc

    cred_type = cred_info.get("type", "service_account")
    if cred_type == "authorized_user":
        creds = oauth_creds.Credentials.from_authorized_user_info(cred_info, scopes=GSC_ONBOARD_SCOPES)
    else:
        creds = service_account.Credentials.from_service_account_info(cred_info, scopes=GSC_ONBOARD_SCOPES)

    session = requests.Session()
    if no_proxy:
        session.trust_env = False
    creds.refresh(Request(session=session))
    if not creds.token:
        raise ConfigError("无法获取 Google OAuth2 access token。")
    return str(creds.token)


# ──────────────────────────────────────────────
# Pure REST Clients (Cloudflare + Google + DoH)
# ──────────────────────────────────────────────

class CloudflareClient:
    """Thin pure-REST Cloudflare v4 client (no-proxy by default)."""

    def __init__(
        self,
        api_token: str,
        *,
        account_id: str = "",
        use_proxy: bool = False,
        timeout: int = 20,
        session: Any = None,
    ):
        import requests

        self._token = api_token
        self.account_id = account_id
        self._timeout = timeout
        self._session = session or requests.Session()
        if not use_proxy and hasattr(self._session, "trust_env"):
            self._session.trust_env = False

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{CF_API_BASE}/{path.lstrip('/')}"
        if params:
            url = f"{url}?{urlencode({k: v for k, v in params.items() if v is not None})}"

        resp = self._session.request(
            method=method.upper(),
            url=url,
            headers=self._headers(),
            json=body,
            timeout=self._timeout,
        )
        raw: Any = None
        try:
            raw = resp.json()
        except Exception:
            raw = None

        if resp.status_code >= 400 or (isinstance(raw, dict) and raw.get("success") is False):
            msg = resp.text[:400]
            if isinstance(raw, dict) and raw.get("errors"):
                errs = raw["errors"]
                if isinstance(errs, list) and errs:
                    msg = "; ".join(f"{e.get('code')}: {e.get('message')}" for e in errs if isinstance(e, dict))
            raise ApiError("Cloudflare", resp.status_code, msg, raw)

        return raw.get("result") if isinstance(raw, dict) else raw

    def verify_token(self) -> dict[str, Any]:
        res = self.request("GET", "user/tokens/verify")
        return res if isinstance(res, dict) else {}

    def find_zone(self, domain: str) -> dict[str, Any] | None:
        res = self.request("GET", "zones", params={"name": normalize_domain(domain), "per_page": 20})
        if isinstance(res, list) and res:
            for z in res:
                if normalize_domain(str(z.get("name") or "")) == normalize_domain(domain):
                    return z
            return res[0]
        return None

    def create_zone(self, domain: str, account_id: str | None = None) -> dict[str, Any]:
        acc = (account_id or self.account_id).strip()
        if not acc:
            raise ConfigError("新建 Cloudflare Zone 需要 account_id（请在 ~/.config/site-ops/cloudflare.json 或 CLOUDFLARE_ACCOUNT_ID 中配置）。")
        res = self.request(
            "POST",
            "zones",
            body={"name": normalize_domain(domain), "account": {"id": acc}, "type": "full"},
        )
        return res if isinstance(res, dict) else {}

    def list_txt_records(self, zone_id: str, domain: str) -> list[dict[str, Any]]:
        res = self.request(
            "GET",
            f"zones/{zone_id}/dns_records",
            params={"type": "TXT", "name": normalize_domain(domain), "per_page": 100},
        )
        return res if isinstance(res, list) else []

    def create_txt_record(self, zone_id: str, domain: str, content: str, *, ttl: int = 120) -> dict[str, Any]:
        res = self.request(
            "POST",
            f"zones/{zone_id}/dns_records",
            body={
                "type": "TXT",
                "name": normalize_domain(domain),
                "content": content,
                "ttl": ttl,
            },
        )
        return res if isinstance(res, dict) else {}

    def list_pages_domains(self, project_name: str, account_id: str | None = None) -> list[dict[str, Any]]:
        acc = (account_id or self.account_id).strip()
        if not acc:
            raise ConfigError("查询 Cloudflare Pages 域名需要 account_id。")
        res = self.request("GET", f"accounts/{acc}/pages/projects/{quote(project_name, safe='')}/domains")
        return res if isinstance(res, list) else []

    def add_pages_domain(self, project_name: str, domain: str, account_id: str | None = None) -> dict[str, Any]:
        acc = (account_id or self.account_id).strip()
        if not acc:
            raise ConfigError("绑定 Cloudflare Pages 域名需要 account_id。")
        res = self.request(
            "POST",
            f"accounts/{acc}/pages/projects/{quote(project_name, safe='')}/domains",
            body={"name": normalize_domain(domain)},
        )
        return res if isinstance(res, dict) else {}


class GoogleGscOnboardClient:
    """Thin pure-REST client for Google Site Verification v1 & Search Console v3."""

    def __init__(
        self,
        access_token: str,
        *,
        no_proxy: bool = False,
        timeout: int = 25,
        session: Any = None,
    ):
        import requests

        self._token = access_token
        self._timeout = timeout
        self._session = session or requests.Session()
        if no_proxy and hasattr(self._session, "trust_env"):
            self._session.trust_env = False

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        full_url = f"{url}?{urlencode(params)}" if params else url
        resp = self._session.request(
            method=method.upper(),
            url=full_url,
            headers=self._headers(),
            json=body,
            timeout=self._timeout,
        )
        if resp.status_code >= 400:
            msg = resp.text[:400]
            raw: Any = None
            try:
                raw = resp.json()
                err = raw.get("error", {}) if isinstance(raw, dict) else {}
                if isinstance(err, dict) and err.get("message"):
                    msg = str(err["message"])
            except Exception:
                pass
            raise ApiError("Google", resp.status_code, msg, raw)
        if not resp.text or not resp.text.strip():
            return {}
        return resp.json()

    # ── Site Verification v1 ──

    def list_verified_resources(self) -> list[dict[str, Any]]:
        data = self.request("GET", f"{SV_API_BASE}/webResource")
        items = data.get("items") or []
        return items if isinstance(items, list) else []

    def get_web_resource(self, domain: str) -> dict[str, Any] | None:
        res_id = quote(f"dns://{normalize_domain(domain)}", safe="")
        try:
            return self.request("GET", f"{SV_API_BASE}/webResource/{res_id}")
        except ApiError as exc:
            if exc.status_code in (403, 404):
                return None
            raise

    def get_dns_txt_token(self, domain: str) -> str:
        data = self.request(
            "POST",
            f"{SV_API_BASE}/token",
            body={
                "site": {"type": "INET_DOMAIN", "identifier": normalize_domain(domain)},
                "verificationMethod": "DNS_TXT",
            },
        )
        tok = str(data.get("token") or "").strip()
        if not tok:
            raise ApiError("Google", 500, "Site Verification API 未返回 token")
        return tok

    def verify_dns_txt(self, domain: str) -> dict[str, Any]:
        return self.request(
            "POST",
            f"{SV_API_BASE}/webResource",
            params={"verificationMethod": "DNS_TXT"},
            body={"site": {"type": "INET_DOMAIN", "identifier": normalize_domain(domain)}},
        )

    def update_web_resource_owners(self, domain: str, owners: list[str]) -> dict[str, Any]:
        res_id = quote(f"dns://{normalize_domain(domain)}", safe="")
        return self.request(
            "PUT",
            f"{SV_API_BASE}/webResource/{res_id}",
            body={
                "site": {"type": "INET_DOMAIN", "identifier": normalize_domain(domain)},
                "owners": owners,
            },
        )

    # ── Search Console v3 (webmasters) ──

    def list_gsc_sites(self) -> list[dict[str, Any]]:
        data = self.request("GET", f"{GSC_API_BASE}/sites")
        entries = data.get("siteEntry") or []
        return entries if isinstance(entries, list) else []

    def add_gsc_site(self, site_url: str) -> dict[str, Any]:
        return self.request("PUT", f"{GSC_API_BASE}/sites/{quote(site_url, safe='')}")

    def list_sitemaps(self, site_url: str) -> list[dict[str, Any]]:
        try:
            data = self.request("GET", f"{GSC_API_BASE}/sites/{quote(site_url, safe='')}/sitemaps")
            items = data.get("sitemap") or []
            return items if isinstance(items, list) else []
        except ApiError as exc:
            if exc.status_code in (403, 404):
                return []
            raise

    def submit_sitemap(self, site_url: str, feedpath: str) -> dict[str, Any]:
        return self.request(
            "PUT",
            f"{GSC_API_BASE}/sites/{quote(site_url, safe='')}/sitemaps/{quote(feedpath, safe='')}",
        )


def query_public_txt_doh(domain: str, *, timeout: int = 8, session: Any = None) -> list[str]:
    """Query public DNS-over-HTTPS (Cloudflare 1.1.1.1 & Google 8.8.8.8) for TXT records."""
    import requests

    sess = session or requests.Session()
    if hasattr(sess, "trust_env"):
        sess.trust_env = False
    norm = normalize_domain(domain)
    found: list[str] = []
    endpoints = [
        f"https://cloudflare-dns.com/dns-query?name={quote(norm)}&type=TXT",
        f"https://dns.google/resolve?name={quote(norm)}&type=TXT",
    ]
    for url in endpoints:
        try:
            r = sess.get(url, headers={"Accept": "application/dns-json"}, timeout=timeout)
            if not r.ok:
                continue
            data = r.json()
            for ans in data.get("Answer") or []:
                raw = str(ans.get("data") or "").strip().strip('"').replace('" "', "")
                if raw and raw not in found:
                    found.append(raw)
        except Exception:
            continue
    return found


def _normalize_txt(val: str) -> str:
    return str(val or "").strip().strip('"').replace('" "', "").strip()


# ──────────────────────────────────────────────
# Local Registry Upsert (google-api.json)
# ──────────────────────────────────────────────

def upsert_gsc_in_claude_seo(path: Path, *, domain: str) -> bool:
    """Idempotently record `gsc: sc-domain:<domain>` in ~/.config/claude-seo/google-api.json without clobbering `ga4`."""
    norm = normalize_domain(domain)
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ConfigError(f"{path} 顶层必须是 JSON 对象")
    else:
        data = {}

    props = data.setdefault("properties", {})
    if not isinstance(props, dict):
        raise ConfigError(f"{path} 的 properties 字段必须是对象")

    existing = dict(props.get(norm) or {}) if isinstance(props.get(norm), dict) else {}
    target_gsc = f"sc-domain:{norm}"
    updated = dict(existing)
    updated["gsc"] = target_gsc
    if props.get(norm) == updated:
        return False
    props[norm] = updated
    _atomic_write_json(path, data)
    return True


# ──────────────────────────────────────────────
# Subcommand Handlers
# ──────────────────────────────────────────────

def run_check(args: argparse.Namespace, *, cf_client: CloudflareClient | None = None, gsc_client: GoogleGscOnboardClient | None = None) -> int:
    checks: list[dict[str, Any]] = []

    # 1. Cloudflare token check
    try:
        if cf_client is None:
            cf_cfg = load_cloudflare_config(args.cf_config)
            cf_client = CloudflareClient(cf_cfg["api_token"], account_id=cf_cfg["account_id"], use_proxy=bool(args.cf_use_proxy))
        v = cf_client.verify_token()
        checks.append({"component": "Cloudflare API Token", "ok": True, "detail": f"status={v.get('status', 'active')}, account_id={'已配' if cf_client.account_id else '未配'}"})
    except Exception as exc:
        checks.append({"component": "Cloudflare API Token", "ok": False, "detail": str(exc)})

    # 2. Google OAuth/SA + Site Verification + Search Console check
    try:
        if gsc_client is None:
            cred_info, src, mode = load_google_credentials(
                oauth_token_path=args.oauth_token,
                sa_file=args.sa_file,
                use_sa=bool(args.use_sa),
            )
            tok = build_google_access_token(cred_info, no_proxy=bool(args.google_no_proxy))
            gsc_client = GoogleGscOnboardClient(tok, no_proxy=bool(args.google_no_proxy))
            auth_detail = f"mode={mode}, source={src}"
        else:
            auth_detail = "injected-client"
        sv_items = gsc_client.list_verified_resources()
        checks.append({"component": "Google Site Verification API", "ok": True, "detail": f"{auth_detail}, verified_resources={len(sv_items)}"})
        gsc_sites = gsc_client.list_gsc_sites()
        checks.append({"component": "Google Search Console API", "ok": True, "detail": f"visible_sites={len(gsc_sites)}"})
    except Exception as exc:
        checks.append({"component": "Google API (Site Verification / GSC)", "ok": False, "detail": str(exc)})

    # 3. Auto-discovered Service Account email for owner delegation
    cs_path = Path(args.claude_seo_config).expanduser() if args.claude_seo_config else DEFAULT_CLAUDE_SEO_CONFIG
    sa_email = discover_service_account_email(cs_path, sa_file=args.sa_file)
    checks.append({
        "component": "自动授权 Service Account",
        "ok": bool(sa_email),
        "detail": sa_email or "未在 google-api.json 中检测到 service_account（可用 --grant-owner 手动指定）",
    })

    if args.format == "json":
        print(json.dumps({"command": "check", "checks": checks}, ensure_ascii=False, indent=2))
    else:
        print("# GSC + Cloudflare 域名自动化前置巡检\n")
        for c in checks:
            icon = "✅" if c["ok"] else "❌"
            print(f"- {icon} **{c['component']}** — {c['detail']}")

    return 0 if all(c["ok"] for c in checks[:3]) else 1


def run_status(
    args: argparse.Namespace,
    *,
    cf_client: CloudflareClient,
    gsc_client: GoogleGscOnboardClient,
    doh_fn: Any = query_public_txt_doh,
) -> int:
    domain = normalize_domain(args.domain)
    if not DOMAIN_RE.match(domain):
        raise ConfigError(f"域名格式不合法: {args.domain!r}")

    zone = cf_client.find_zone(domain)
    cf_txts: list[str] = []
    if zone and zone.get("id"):
        cf_txts = [_normalize_txt(r.get("content", "")) for r in cf_client.list_txt_records(zone["id"], domain)]
    doh_txts = doh_fn(domain)
    sv_res = gsc_client.get_web_resource(domain)
    gsc_url = f"sc-domain:{domain}"
    gsc_sites = gsc_client.list_gsc_sites()
    gsc_entry = next((s for s in gsc_sites if s.get("siteUrl") == gsc_url), None)
    sitemaps = gsc_client.list_sitemaps(gsc_url) if gsc_entry else []

    out = {
        "command": "status",
        "domain": domain,
        "cloudflare_zone": {
            "id": zone.get("id"),
            "status": zone.get("status"),
            "name_servers": zone.get("name_servers") or [],
        } if zone else None,
        "cloudflare_google_txt": [t for t in cf_txts if t.startswith("google-site-verification=")],
        "public_doh_google_txt": [t for t in doh_txts if t.startswith("google-site-verification=")],
        "site_verification": {
            "verified": bool(sv_res),
            "owners": (sv_res or {}).get("owners") or [],
        },
        "gsc_property": {
            "site_url": gsc_url,
            "present": bool(gsc_entry),
            "permission_level": (gsc_entry or {}).get("permissionLevel"),
            "sitemaps": [s.get("path") for s in sitemaps],
        },
    }

    if args.format == "json":
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"# 域名接入状态 · `{domain}`\n")
        if out["cloudflare_zone"]:
            z = out["cloudflare_zone"]
            print(f"- **Cloudflare Zone**：`{z['id']}` (`status={z['status']}`, NS: `{', '.join(z['name_servers'])}`)")
        else:
            print("- **Cloudflare Zone**：❌ 未创建")
        print(f"- **CF 验证 TXT**：{len(out['cloudflare_google_txt'])} 条 · **公网 DoH 可见**：{len(out['public_doh_google_txt'])} 条")
        sv = out["site_verification"]
        print(f"- **Google 所有权验证**：{'✅ 已验证' if sv['verified'] else '❌ 未验证'}" + (f"（owners: {', '.join(sv['owners'])}）" if sv["owners"] else ""))
        gsc = out["gsc_property"]
        print(f"- **GSC 属性 (`{gsc_url}`)**：{'✅ 已添加 (' + str(gsc['permission_level']) + ')' if gsc['present'] else '❌ 未添加'}")
        print(f"- **已提交 Sitemap**：{', '.join(f'`{s}`' for s in gsc['sitemaps']) if gsc['sitemaps'] else '无'}")
    return 0


def run_onboard(
    args: argparse.Namespace,
    *,
    cf_client: CloudflareClient,
    gsc_client: GoogleGscOnboardClient,
    claude_seo_path: Path,
    doh_fn: Any = query_public_txt_doh,
    sleep_fn: Any = time.sleep,
) -> tuple[int, dict[str, Any]]:
    domain = normalize_domain(args.domain)
    if not DOMAIN_RE.match(domain):
        raise ConfigError(f"域名格式不合法: {args.domain!r}")

    sitemap_path = "/" + str(args.sitemap_path or "/sitemap.xml").lstrip("/")
    sitemap_url = f"https://{domain}{sitemap_path}"
    gsc_site_url = f"sc-domain:{domain}"

    # Determine extra owners to delegate (default: auto-detected claude-seo SA email)
    grant_owners: list[str] = []
    if not args.no_grant_sa:
        sa_email = discover_service_account_email(claude_seo_path, sa_file=args.sa_file)
        if sa_email:
            grant_owners.append(sa_email)
    for raw in args.grant_owner or []:
        for part in str(raw).split(","):
            em = part.strip()
            if em:
                if not EMAIL_RE.match(em):
                    raise ConfigError(f"--grant-owner 邮箱格式非法: {em!r}")
                if em not in grant_owners:
                    grant_owners.append(em)

    steps: list[dict[str, Any]] = []
    warnings: list[str] = []

    # Step 1: Ensure Cloudflare Zone (and optional Pages custom domain)
    zone = cf_client.find_zone(domain)
    zone_id = str(zone.get("id") or "") if zone else ""
    zone_status = str(zone.get("status") or "") if zone else ""
    zone_ns = list(zone.get("name_servers") or []) if zone else []

    if zone_id:
        steps.append({
            "step": "1. Cloudflare Zone",
            "status": "reused",
            "detail": f"已存在 Zone `{zone_id}` (`status={zone_status}`)",
        })
    elif args.apply:
        created_zone = cf_client.create_zone(domain)
        zone_id = str(created_zone.get("id") or "")
        zone_status = str(created_zone.get("status") or "pending")
        zone_ns = list(created_zone.get("name_servers") or [])
        steps.append({
            "step": "1. Cloudflare Zone",
            "status": "applied",
            "detail": f"已创建 Zone `{zone_id}`，请确认注册商 NS 指向：`{', '.join(zone_ns)}`",
        })
    else:
        steps.append({
            "step": "1. Cloudflare Zone",
            "status": "planned",
            "detail": f"将在 Cloudflare 账号下新建 Zone `{domain}` (type=full，不写 VPS A 记录)",
        })

    if zone_status and zone_status.lower() != "active":
        warnings.append(
            f"Cloudflare Zone 当前状态为 `{zone_status}`（尚未 active）；"
            f"若注册商 NS 尚未切到 `{', '.join(zone_ns) or 'Cloudflare NS'}`，TXT 写入会成功但 Google 公网验证可能等待/超时。"
        )

    # Optional Step 1.5: Cloudflare Pages custom domain binding
    if args.pages_project:
        existing_pages_domains: set[str] = set()
        try:
            existing_pages_domains = {
                normalize_domain(str(d.get("name") or ""))
                for d in cf_client.list_pages_domains(args.pages_project)
            }
        except ApiError as exc:
            warnings.append(f"无法读取 Cloudflare Pages `{args.pages_project}` 域名列表（{exc.message}）")
        if domain in existing_pages_domains:
            steps.append({"step": "1.5 Cloudflare Pages 域名", "status": "reused", "detail": f"`{domain}` 已绑定至 Pages 项目 `{args.pages_project}`"})
        elif args.apply:
            cf_client.add_pages_domain(args.pages_project, domain)
            steps.append({"step": "1.5 Cloudflare Pages 域名", "status": "applied", "detail": f"已将 `{domain}` 绑定至 Pages 项目 `{args.pages_project}`"})
        else:
            steps.append({"step": "1.5 Cloudflare Pages 域名", "status": "planned", "detail": f"将把 `{domain}` 绑定至 Pages 项目 `{args.pages_project}`"})

    # Step 2: Check existing Google Site Verification & get DNS_TXT token if needed
    sv_res = gsc_client.get_web_resource(domain)
    already_verified = sv_res is not None
    txt_token = ""

    if already_verified:
        steps.append({"step": "2. 获取 Google 验证令牌", "status": "ok", "detail": "域名已完成 Google 所有权验证，跳过申请新令牌与重复写 TXT"})
    else:
        txt_token = gsc_client.get_dns_txt_token(domain)
        steps.append({"step": "2. 获取 Google 验证令牌", "status": "ok", "detail": f"已获取 `DNS_TXT` 令牌 (`{txt_token[:32]}...`)"})

        # Step 3: Idempotently write TXT record in Cloudflare
        existing_txts: list[str] = []
        if zone_id:
            existing_txts = [_normalize_txt(r.get("content", "")) for r in cf_client.list_txt_records(zone_id, domain)]
        if _normalize_txt(txt_token) in existing_txts:
            steps.append({"step": "3. 写入 Cloudflare TXT", "status": "reused", "detail": "Cloudflare 中已存在该验证 TXT 记录，跳过写入"})
        elif args.apply:
            if not zone_id:
                raise ConfigError(f"无法写入 TXT：Cloudflare Zone `{domain}` 不存在且未创建成功。")
            cf_client.create_txt_record(zone_id, domain, txt_token, ttl=120)
            steps.append({"step": "3. 写入 Cloudflare TXT", "status": "applied", "detail": f"已写入 `@` TXT 记录 (TTL=120s)"})
        else:
            steps.append({"step": "3. 写入 Cloudflare TXT", "status": "planned", "detail": f"将向 Cloudflare Zone 写入 `@` TXT 记录 (TTL=120s)"})

        # Step 4: Wait for DoH propagation + call Google verify
        if args.apply:
            doh_seen = False
            max_doh_polls = max(1, int(args.doh_polls))
            for poll in range(max_doh_polls):
                pub_txts = doh_fn(domain)
                if _normalize_txt(txt_token) in pub_txts:
                    doh_seen = True
                    break
                if poll + 1 < max_doh_polls:
                    sleep_fn(float(args.doh_interval))

            verified_ok = False
            last_err = ""
            max_retries = max(1, int(args.verify_retries))
            for attempt in range(1, max_retries + 1):
                if attempt == 1:
                    sleep_fn(2.0 if doh_seen else float(args.verify_wait))
                else:
                    sleep_fn(float(args.verify_wait) * attempt)
                try:
                    sv_res = gsc_client.verify_dns_txt(domain)
                    verified_ok = True
                    break
                except ApiError as exc:
                    last_err = exc.message
                    if exc.status_code not in (400, 404, 429, 500, 502, 503, 504):
                        raise

            if not verified_ok:
                steps.append({
                    "step": "4. Google 所有权验证",
                    "status": "failed",
                    "detail": f"重试 {max_retries} 次仍未通过（DoH 可见={doh_seen}；最后报错：{last_err}）。请确认域名 NS 已切至 Cloudflare 后重跑本命令（幂等续跑）。",
                })
                res = {
                    "command": "onboard",
                    "apply": True,
                    "ok": False,
                    "domain": domain,
                    "gsc_site_url": gsc_site_url,
                    "steps": steps,
                    "warnings": warnings,
                }
                _emit_onboard(res, args.format)
                return 1, res

            steps.append({
                "step": "4. Google 所有权验证",
                "status": "applied",
                "detail": f"域名 `{domain}` DNS_TXT 所有权验证通过（DoH 预检={'命中' if doh_seen else '回退直验'}）",
            })
        else:
            steps.append({
                "step": "4. Google 所有权验证",
                "status": "planned",
                "detail": f"将轮询 1.1.1.1/8.8.8.8 DoH 确认 TXT 生效并调用 Site Verification `insert(DNS_TXT)`",
            })

    # Step 5: Delegate verified Owner permission to Service Account (and any extra --grant-owner)
    current_owners = list((sv_res or {}).get("owners") or [])
    missing_owners = [em for em in grant_owners if em.lower() not in {o.lower() for o in current_owners}]
    if grant_owners:
        if not missing_owners and (already_verified or args.apply):
            steps.append({"step": "5. 授权 Service Account Owner", "status": "ok", "detail": f"已在 owners 列表中：{', '.join(grant_owners)}"})
        elif args.apply:
            # Refresh current owners after fresh verification if empty
            if not current_owners:
                fresh = gsc_client.get_web_resource(domain)
                current_owners = list((fresh or {}).get("owners") or [])
            merged_owners = list(current_owners)
            for em in missing_owners:
                if em.lower() not in {o.lower() for o in merged_owners}:
                    merged_owners.append(em)
            gsc_client.update_web_resource_owners(domain, merged_owners)
            steps.append({"step": "5. 授权 Service Account Owner", "status": "applied", "detail": f"已将 {', '.join(missing_owners)} 加入 GSC 验证 Owner（周报/监控零手工直通）"})
        else:
            steps.append({"step": "5. 授权 Service Account Owner", "status": "planned", "detail": f"验证后将自动把 {', '.join(missing_owners or grant_owners)} 加入 Verified Owners"})

    # Step 6: Add sc-domain to GSC + Submit Sitemap + Upsert google-api.json
    gsc_sites = gsc_client.list_gsc_sites()
    has_gsc_site = any(s.get("siteUrl") == gsc_site_url for s in gsc_sites)
    if has_gsc_site:
        steps.append({"step": "6. 绑定 GSC 域资源", "status": "reused", "detail": f"`{gsc_site_url}` 已存在于 Search Console"})
    elif args.apply:
        gsc_client.add_gsc_site(gsc_site_url)
        steps.append({"step": "6. 绑定 GSC 域资源", "status": "applied", "detail": f"已添加 `{gsc_site_url}`"})
    else:
        steps.append({"step": "6. 绑定 GSC 域资源", "status": "planned", "detail": f"将添加 `{gsc_site_url}` 至 Search Console"})

    if not args.no_sitemap:
        existing_sitemaps = [s.get("path") for s in gsc_client.list_sitemaps(gsc_site_url)] if has_gsc_site else []
        if sitemap_url in existing_sitemaps:
            steps.append({"step": "7. 提交 Sitemap", "status": "reused", "detail": f"`{sitemap_url}` 已在 GSC 中，跳过重复提交"})
        elif args.apply:
            gsc_client.submit_sitemap(gsc_site_url, sitemap_url)
            steps.append({"step": "7. 提交 Sitemap", "status": "applied", "detail": f"已提交 `{sitemap_url}`"})
        else:
            steps.append({"step": "7. 提交 Sitemap", "status": "planned", "detail": f"将提交 `{sitemap_url}`"})

    if not args.no_write_registry:
        if args.apply:
            changed = upsert_gsc_in_claude_seo(claude_seo_path, domain=domain)
            steps.append({
                "step": "8. 回写本地台账",
                "status": "applied" if changed else "ok",
                "detail": f"{'已更新' if changed else '已是最新'} `{claude_seo_path}` (`gsc={gsc_site_url}`)",
            })
        else:
            steps.append({
                "step": "8. 回写本地台账",
                "status": "planned",
                "detail": f"将幂等回写 `{claude_seo_path}` (`gsc={gsc_site_url}`)",
            })

    ga4_next_cmd = (
        f"python3 {SCRIPT_DIR / 'ga4_admin_provision.py'} init "
        f"--domain {domain} --archetype {args.ga4_archetype or '<archetype>'} --apply"
    )
    res = {
        "command": "onboard",
        "apply": bool(args.apply),
        "ok": True,
        "domain": domain,
        "gsc_site_url": gsc_site_url,
        "sitemap_url": None if args.no_sitemap else sitemap_url,
        "zone_id": zone_id,
        "grant_owners": grant_owners,
        "steps": steps,
        "warnings": warnings,
        "next_ga4_command": ga4_next_cmd,
    }
    _emit_onboard(res, args.format)
    return 0, res


def _emit_onboard(res: dict[str, Any], fmt: str) -> None:
    if fmt == "json":
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    mode = "APPLY（已执行）" if res["apply"] else "DRY-RUN（仅预览，追加 --apply 执行）"
    lines = [
        f"# 域名自动接入（Cloudflare + Site Verification + GSC）· `{res['domain']}` · {mode}",
        "",
    ]
    for st in res["steps"]:
        badge = {"applied": "✅", "reused": "♻️", "ok": "✅", "planned": "📝 [dry-run]", "failed": "❌"}.get(st["status"], "•")
        lines.append(f"- {badge} **{st['step']}** — {st['detail']}")
    if res.get("warnings"):
        lines.append("")
        lines.append("## 注意事项")
        for w in res["warnings"]:
            lines.append(f"- ⚠️ {w}")
    if res.get("next_ga4_command"):
        lines.append("")
        lines.append("## 下一步串联（GA4 初始化）")
        lines.append(f"```bash\n{res['next_ga4_command']}\n```")
    print("\n".join(lines))


# ──────────────────────────────────────────────
# CLI Parser
# ──────────────────────────────────────────────

def _add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--cf-config", help=f"Cloudflare JSON config path (default: {DEFAULT_CF_CONFIG})")
    p.add_argument("--cf-use-proxy", action="store_true", help="Allow HTTP(S)_PROXY for Cloudflare API (disabled by default)")
    p.add_argument("--oauth-token", help=f"Google OAuth authorized_user JSON path (default: {DEFAULT_GSC_OAUTH_TOKEN})")
    p.add_argument("--use-sa", action="store_true", help="Use Service Account instead of personal OAuth token (not recommended for UI visibility)")
    p.add_argument("--sa-file", help="Optional Service Account JSON path (for --use-sa or auto-detecting SA owner email)")
    p.add_argument("--claude-seo-config", help=f"Path to google-api.json (default: {DEFAULT_CLAUDE_SEO_CONFIG})")
    p.add_argument("--google-no-proxy", action="store_true", help="Disable HTTP(S)_PROXY for Google API requests")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format (default: markdown)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Idempotent Cloudflare DNS + Google Site Verification + GSC onboarding CLI (dry-run by default)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # check
    p_check = sub.add_parser("check", help="Read-only verification of Cloudflare & Google API credentials")
    _add_common_args(p_check)

    # auth
    p_auth = sub.add_parser("auth", help="One-time browser OAuth 2.0 login saving JSON token (chmod 600, no pickle)")
    p_auth.add_argument("--client-secrets", help="Path to GCP OAuth Desktop client_secret.json (auto-reuses google-ads token_file if omitted)")
    p_auth.add_argument("--google-ads-config", help=f"Path to google-ads.json for client_id reuse (default: {DEFAULT_GOOGLE_ADS_CONFIG})")
    p_auth.add_argument("--out", help=f"Output OAuth token JSON path (default: {DEFAULT_GSC_OAUTH_TOKEN})")
    p_auth.add_argument("--no-browser", action="store_true", help="Print auth URL without auto-opening browser")
    p_auth.add_argument("--timeout", type=int, default=180, help="Callback wait timeout in seconds (default: 180)")

    # status
    p_status = sub.add_parser("status", help="Read-only inspection of a domain's CF zone, TXT, verification, and GSC status")
    _add_common_args(p_status)
    p_status.add_argument("--domain", required=True, help="Target domain (e.g. example.org)")

    # onboard
    p_onb = sub.add_parser("onboard", help="Idempotent Cloudflare TXT + Google Site Verification + GSC + Sitemap onboarding (dry-run default)")
    _add_common_args(p_onb)
    p_onb.add_argument("--domain", required=True, help="Target domain (e.g. example.org)")
    p_onb.add_argument("--pages-project", help="Optional Cloudflare Pages project name to attach this custom domain to")
    p_onb.add_argument("--sitemap-path", default="/sitemap.xml", help="Sitemap path relative to https://<domain> (default: /sitemap.xml)")
    p_onb.add_argument("--no-sitemap", action="store_true", help="Skip submitting sitemap to GSC")
    p_onb.add_argument("--grant-owner", action="append", help="Extra owner email(s) to add to verified webResource (comma-separated or repeatable)")
    p_onb.add_argument("--no-grant-sa", action="store_true", help="Do not auto-add claude-seo Service Account as verified Owner")
    p_onb.add_argument("--doh-polls", type=int, default=6, help="Max public DoH polls after TXT creation (default: 6)")
    p_onb.add_argument("--doh-interval", type=float, default=5.0, help="Seconds between DoH polls (default: 5.0)")
    p_onb.add_argument("--verify-retries", type=int, default=5, help="Max Google Site Verification insert attempts (default: 5)")
    p_onb.add_argument("--verify-wait", type=float, default=8.0, help="Base backoff wait in seconds between verify retries (default: 8.0)")
    p_onb.add_argument("--ga4-archetype", help="Optional archetype hint printed in the follow-up ga4_admin_provision.py init command")
    p_onb.add_argument("--no-write-registry", action="store_true", help="Skip updating ~/.config/claude-seo/google-api.json")
    p_onb.add_argument("--apply", action="store_true", help="Actually execute write calls (default is dry-run)")

    return parser


def main(
    argv: list[str] | None = None,
    *,
    cf_client: CloudflareClient | None = None,
    gsc_client: GoogleGscOnboardClient | None = None,
    doh_fn: Any = query_public_txt_doh,
    sleep_fn: Any = time.sleep,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "auth":
            gads_path = Path(args.google_ads_config).expanduser() if args.google_ads_config else DEFAULT_GOOGLE_ADS_CONFIG
            client_cfg, src = discover_oauth_client_config(
                client_secrets_path=args.client_secrets,
                google_ads_config_path=gads_path,
            )
            out_path = Path(args.out).expanduser() if args.out else DEFAULT_GSC_OAUTH_TOKEN
            print(f"使用 OAuth 客户端配置来源: {src}", file=sys.stderr)
            saved = run_interactive_oauth_login(
                client_cfg=client_cfg,
                output_path=out_path,
                no_browser=bool(args.no_browser),
                timeout_seconds=args.timeout,
            )
            print(f"✅ 授权成功！已安全写入（权限 0600，不含 pickle）：{saved}")
            return 0

        if args.command == "check":
            return run_check(args, cf_client=cf_client, gsc_client=gsc_client)

        cs_path = Path(args.claude_seo_config).expanduser() if args.claude_seo_config else DEFAULT_CLAUDE_SEO_CONFIG

        if cf_client is None:
            cf_cfg = load_cloudflare_config(args.cf_config)
            cf_client = CloudflareClient(
                cf_cfg["api_token"],
                account_id=cf_cfg["account_id"],
                use_proxy=bool(args.cf_use_proxy),
            )
        if gsc_client is None:
            cred_info, _src, _mode = load_google_credentials(
                oauth_token_path=args.oauth_token,
                sa_file=args.sa_file,
                use_sa=bool(args.use_sa),
            )
            tok = build_google_access_token(cred_info, no_proxy=bool(args.google_no_proxy))
            gsc_client = GoogleGscOnboardClient(tok, no_proxy=bool(args.google_no_proxy))

        if args.command == "status":
            return run_status(args, cf_client=cf_client, gsc_client=gsc_client, doh_fn=doh_fn)
        if args.command == "onboard":
            code, _ = run_onboard(
                args,
                cf_client=cf_client,
                gsc_client=gsc_client,
                claude_seo_path=cs_path,
                doh_fn=doh_fn,
                sleep_fn=sleep_fn,
            )
            return code
        raise ConfigError(f"未知命令: {args.command}")
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 2
    except ApiError as exc:
        print(f"API 错误: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"运行错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
