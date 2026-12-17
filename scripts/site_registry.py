#!/usr/bin/env python3
"""
site_registry.py — Read-only Multi-Site Registry Loader & Consistency Auditor.

Responsibility:
  Reads the existing private local site registry (default: ~/.config/site-ops/sites.json,
  matching ga4_ops_query.py and site-daily-ops) merged with ~/.config/claude-seo/google-api.json,
  validates schema/safety (never storing secrets in sites.json), and checks each active site's
  local repository hygiene and cross-source drift (workflows, ops-log.md, archive freshness,
  optional backlink-platform SQLite DB, optional repos directory, optional legacy seo-project
  config.json). Strictly read-only: never mutates any file or makes network requests.

Inputs:
  audit | list                        Subcommand (default: audit)
  --sites-config <path>               Registry path (default: $SEO_SITES_CONFIG or ~/.config/site-ops/sites.json)
  --claude-seo-config <path>          GA4/GSC base map (default: ~/.config/claude-seo/google-api.json)
  --backlinks-db <path>               Optional read-only SQLite path (e.g. backlink-platform/data/backlinks.db)
  --repos-dir <path>                  Optional parent directory containing site repos to detect unregistered ones
  --seo-project-config <path>         Optional legacy seo-project/config.json (reads domains/GA4 IDs only)
  --status <active|paused|parked|archived|all>
                                      Filter displayed/audited sites (default: all)
  --stale-days <int>                  Max age in days for latest reports/archive/YYYY-MM-DD (default: 10)
  --today <YYYY-MM-DD>                Override reference date (for deterministic tests)
  --format <markdown|json>            Output format (default: markdown)
  --strict                            Exit with code 1 when any RED finding exists

Exit codes:
  0 = ok (or warnings only without --strict)
  1 = RED findings present with --strict
  2 = missing/invalid registry config or CLI arguments

Examples:
  python3 scripts/site_registry.py audit
  python3 scripts/site_registry.py audit --repos-dir ~/Documents/GitHub --backlinks-db ~/Documents/GitHub/backlink-auto/backlink-platform/data/backlinks.db
  python3 scripts/site_registry.py list --status active --format json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ga4_ops_query import (  # noqa: E402
    DEFAULT_CLAUDE_SEO_CONFIG,
    DEFAULT_SITES_CONFIG,
    normalize_domain,
)
from ops_log_reminders import (  # noqa: E402
    discover_ops_log_files,
    extract_checkpoints_from_text,
)

VALID_STATUSES = ("active", "paused", "parked", "archived")
DEFAULT_ACTIVE_WORKFLOWS = ("seo-weekly-report.yml", "seo-monitor.yml")
UNIFIED_OPS_LOG = "reports/ops-log.md"
DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SECRET_KEY_RE = re.compile(r"(api_?key|secret|token|passw(?:or)?d|pwd|private_?key|credential|cookie|dsn)", re.IGNORECASE)
ALLOWED_TOP_LEVEL_PATH_KEYS = {"service_account_file", "service_account_path"}
RESERVED_TOP_LEVEL_KEYS = ALLOWED_TOP_LEVEL_PATH_KEYS | {"sites", "ignore"}
SEO_WORKFLOW_RE = re.compile(r"^seo-(?!.*-core\.ya?ml$).*\.ya?ml$", re.IGNORECASE)
SKIP_SCAN_DIRS = {"seo-infra", "seo-project", "node_modules", ".git"}


class RegistryError(Exception):
    """Raised when the registry file cannot be loaded or parsed."""


def resolve_registry_path(cli_path: str | None = None) -> Path:
    if cli_path:
        return Path(cli_path).expanduser()
    env_path = os.environ.get("SEO_SITES_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_SITES_CONFIG


def normalize_ga4_id(raw: Any) -> str:
    if raw is None:
        return ""
    s = str(raw).strip()
    if s.startswith("properties/"):
        s = s.split("/", 1)[1].strip()
    return s


def infer_monetization(entry: dict[str, Any]) -> str:
    explicit = entry.get("monetization") or entry.get("monetization_type")
    if isinstance(explicit, str) and explicit.strip():
        val = explicit.strip().lower()
        if val.startswith("ads"):
            return "ads"
        if val.startswith("saas"):
            return "saas"
        return val
    arch = str(entry.get("archetype") or "").lower()
    if "adsense" in arch or "ads" in arch:
        return "ads"
    if "saas" in arch or "paid" in arch or "subscription" in arch:
        return "saas"
    return "unknown"


def _read_json_dict(path: Path, label: str, required: bool = False) -> dict[str, Any] | None:
    if not path.exists():
        if required:
            raise RegistryError(f"{label} 不存在: {path}")
        return None
    if not path.is_file():
        raise RegistryError(f"{label} 不是文件: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RegistryError(f"{label} JSON 解析失败 ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise RegistryError(f"{label} 顶层必须是 JSON 对象: {path}")
    return data


def load_raw_registry(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (top_level_dict, raw_sites_dict) preserving raw keys for validation."""
    data = _read_json_dict(path, "站点注册表", required=True)
    assert data is not None
    raw_sites = data.get("sites")
    if raw_sites is None:
        raw_sites = {k: v for k, v in data.items() if not k.startswith("_") and k not in RESERVED_TOP_LEVEL_KEYS}
    if not isinstance(raw_sites, dict):
        raise RegistryError(f"站点注册表 `sites` 字段必须是对象: {path}")
    return data, raw_sites


def load_ignore_lists(top_data: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Parse optional top-level `ignore: {domains: [...], repos: [...]}`."""
    raw = top_data.get("ignore")
    if raw is None:
        return set(), set()
    if not isinstance(raw, dict):
        raise RegistryError("站点注册表 `ignore` 字段必须是对象，例如 {\"domains\": [], \"repos\": []}")
    domains_raw = raw.get("domains") or []
    repos_raw = raw.get("repos") or []
    if not isinstance(domains_raw, list) or not isinstance(repos_raw, list):
        raise RegistryError("站点注册表 `ignore.domains` 与 `ignore.repos` 必须是数组")
    ignored_domains = {normalize_domain(str(d)) for d in domains_raw if str(d).strip()}
    ignored_repos: set[str] = set()
    for r in repos_raw:
        s = str(r).strip()
        if not s:
            continue
        ignored_repos.add(s)
        ignored_repos.add(str(Path(s).expanduser()))
    return ignored_domains, ignored_repos


def load_claude_seo_properties(path: Path | None) -> dict[str, dict[str, str]]:
    """Read only non-secret domain -> {ga4_property_id, gsc} from claude-seo google-api.json."""
    if path is None:
        return {}
    data = _read_json_dict(path, "claude-seo 配置", required=False)
    if not data:
        return {}
    props = data.get("properties")
    if not isinstance(props, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for dom, entry in props.items():
        if not isinstance(entry, dict):
            continue
        norm = normalize_domain(str(dom))
        if not norm:
            continue
        out[norm] = {
            "ga4_property_id": normalize_ga4_id(entry.get("ga4")),
            "gsc": str(entry.get("gsc") or "").strip(),
        }
    return out


def load_backlink_projects(db_path: Path | None) -> dict[str, bool] | None:
    """Read domain -> is_active from backlink-platform SQLite DB strictly in read-only mode."""
    if db_path is None:
        return None
    if not db_path.exists() or not db_path.is_file():
        return None
    con = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "projects" not in tables:
            return {}
        cols = {r[1] for r in cur.execute("PRAGMA table_info(projects)").fetchall()}
        if "domain" not in cols:
            return {}
        has_active = "is_active" in cols
        query = "SELECT domain, is_active FROM projects" if has_active else "SELECT domain, 1 FROM projects"
        result: dict[str, bool] = {}
        for dom, active in cur.execute(query).fetchall():
            if not dom:
                continue
            norm = normalize_domain(str(dom))
            if norm:
                result[norm] = bool(active) if active is not None else True
        return result
    finally:
        con.close()


def load_legacy_seo_project(path: Path | None) -> dict[str, dict[str, str]] | None:
    """Read ONLY domain and ga4_property_id from legacy seo-project/config.json (never secrets)."""
    if path is None:
        return None
    data = _read_json_dict(path, "seo-project 配置", required=False)
    if not data:
        return None
    sites = data.get("sites")
    if not isinstance(sites, list):
        return {}
    out: dict[str, dict[str, str]] = {}
    for item in sites:
        if not isinstance(item, dict) or not item.get("domain"):
            continue
        norm = normalize_domain(str(item["domain"]))
        if not norm:
            continue
        out[norm] = {
            "name": str(item.get("name") or "").strip(),
            "ga4_property_id": normalize_ga4_id(item.get("ga4_property_id")),
        }
    return out


def _find_secret_keys(obj: Any, prefix: str = "", allow_top_paths: bool = False) -> list[str]:
    hits: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            if ks.startswith("_"):
                continue
            if allow_top_paths and not prefix and ks in ALLOWED_TOP_LEVEL_PATH_KEYS:
                continue
            if allow_top_paths and not prefix and ks == "sites":
                hits.extend(_find_secret_keys(v, "sites", allow_top_paths=False))
                continue
            full = f"{prefix}.{ks}" if prefix else ks
            if SECRET_KEY_RE.search(ks) and not ks.lower().endswith(("_file", "_path")):
                hits.append(full)
            hits.extend(_find_secret_keys(v, full, allow_top_paths=False))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            hits.extend(_find_secret_keys(item, f"{prefix}[{idx}]", allow_top_paths=False))
    return hits


def _latest_archive_date(repo_dir: Path) -> str | None:
    arch = repo_dir / "reports" / "archive"
    if not arch.is_dir():
        return None
    dates: list[str] = []
    for child in arch.iterdir():
        if child.is_dir() and DATE_DIR_RE.match(child.name):
            try:
                date.fromisoformat(child.name)
                dates.append(child.name)
            except ValueError:
                continue
    return max(dates) if dates else None


def _scan_unregistered_seo_repos(repos_dir: Path, registered_repos: set[Path]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if not repos_dir.is_dir():
        return found
    for child in sorted(repos_dir.iterdir()):
        if not child.is_dir() or child.name.startswith(".") or child.name in SKIP_SCAN_DIRS:
            continue
        resolved = child.resolve()
        if resolved in registered_repos:
            continue
        wf_dir = child / ".github" / "workflows"
        if not wf_dir.is_dir():
            continue
        seo_wfs = sorted(p.name for p in wf_dir.iterdir() if p.is_file() and SEO_WORKFLOW_RE.match(p.name))
        if seo_wfs:
            found.append({
                "name": child.name,
                "path": str(resolved),
                "workflows": seo_wfs,
            })
    return found


def _finding(severity: str, code: str, site: str, message: str) -> dict[str, str]:
    return {"severity": severity, "code": code, "site": site, "message": message}


def audit_registry(
    registry_path: Path,
    *,
    claude_seo_path: Path | None = None,
    backlinks_db_path: Path | None = None,
    repos_dir: Path | None = None,
    seo_project_config_path: Path | None = None,
    status_filter: str = "all",
    stale_days: int = 10,
    today: date | None = None,
) -> dict[str, Any]:
    ref_today = today or date.today()
    top_data, raw_sites = load_raw_registry(registry_path)
    ignored_domains, ignored_repos = load_ignore_lists(top_data)
    claude_props = load_claude_seo_properties(claude_seo_path)
    backlink_projects = load_backlink_projects(backlinks_db_path)
    legacy_sites = load_legacy_seo_project(seo_project_config_path)

    findings: list[dict[str, str]] = []

    if backlinks_db_path is not None and backlink_projects is None:
        findings.append(_finding("YELLOW", "backlinks_db_missing", "*", f"指定的外链库不存在: {backlinks_db_path}"))
    if repos_dir is not None and not repos_dir.is_dir():
        findings.append(_finding("YELLOW", "repos_dir_missing", "*", f"指定的仓库目录不存在: {repos_dir}"))
    if seo_project_config_path is not None and legacy_sites is None:
        findings.append(_finding("INFO", "legacy_config_missing", "*", f"指定的旧 seo-project 配置不存在: {seo_project_config_path}"))

    for key_path in _find_secret_keys(top_data, allow_top_paths=True):
        findings.append(_finding("RED", "secret_key_in_registry", "*", f"注册表包含疑似敏感字段 `{key_path}`，请移出到独立凭据文件"))

    registered_domains: set[str] = set()
    registered_repo_paths: dict[Path, list[str]] = {}
    registered_ga4: dict[str, str] = {}
    site_rows: list[dict[str, Any]] = []

    for raw_key, raw_val in raw_sites.items():
        if str(raw_key).startswith("_"):
            continue
        domain = normalize_domain(str(raw_key))
        if domain in registered_domains:
            findings.append(_finding("RED", "duplicate_domain", domain, f"域名 `{domain}` 在注册表中重复出现"))
            continue
        registered_domains.add(domain)

        if not DOMAIN_RE.match(domain):
            findings.append(_finding("RED", "invalid_domain", domain or str(raw_key), f"域名格式不合法: `{raw_key}`"))

        if isinstance(raw_val, (str, int)):
            entry: dict[str, Any] = {"ga4_property_id": str(raw_val)}
        elif isinstance(raw_val, dict):
            entry = dict(raw_val)
        else:
            findings.append(_finding("RED", "invalid_site_entry", domain, "站点条目必须是对象"))
            continue

        status = str(entry.get("status") or "active").strip().lower()
        if status not in VALID_STATUSES:
            findings.append(_finding("RED", "invalid_status", domain, f"status=`{status}` 非法，允许值: {', '.join(VALID_STATUSES)}"))

        cs_meta = claude_props.get(domain, {})
        explicit_ga4 = normalize_ga4_id(entry.get("ga4_property_id") or entry.get("property_id"))
        ga4_id = explicit_ga4 or cs_meta.get("ga4_property_id", "")
        registered_ga4[domain] = ga4_id
        if ga4_id and not ga4_id.isdigit():
            findings.append(_finding("RED", "invalid_ga4_id", domain, f"GA4 Property ID 必须为纯数字，收到: `{ga4_id}`"))

        repo_raw = str(entry.get("repo") or "").strip()
        repo_path = Path(repo_raw).expanduser() if repo_raw else None
        repo_exists = bool(repo_path and repo_path.is_dir())
        if repo_path and repo_exists:
            registered_repo_paths.setdefault(repo_path.resolve(), []).append(domain)

        is_active = status == "active"
        if "expected_workflows" in entry and isinstance(entry["expected_workflows"], list):
            expected_wfs = [str(w).strip() for w in entry["expected_workflows"] if str(w).strip()]
        else:
            expected_wfs = list(DEFAULT_ACTIVE_WORKFLOWS) if is_active else []

        present_wfs: list[str] = []
        missing_wfs: list[str] = []
        if repo_exists and repo_path is not None:
            wf_dir = repo_path / ".github" / "workflows"
            for wf in expected_wfs:
                if (wf_dir / wf).is_file():
                    present_wfs.append(wf)
                else:
                    missing_wfs.append(wf)

        configured_log = str(entry.get("log_file") or "").strip()
        ops_log_rel: str | None = None
        ops_due = 0
        ops_upcoming = 0
        if repo_exists and repo_path is not None:
            discovered = discover_ops_log_files(repo_path)
            if configured_log and (repo_path / configured_log).is_file():
                ops_log_rel = configured_log
                log_files = [repo_path / configured_log]
            elif discovered:
                ops_log_rel = discovered[0].relative_to(repo_path).as_posix()
                log_files = discovered
            else:
                log_files = []
            for lf in log_files:
                try:
                    parsed = extract_checkpoints_from_text(
                        lf.read_text(encoding="utf-8", errors="replace"),
                        lf.relative_to(repo_path).as_posix(),
                        today=ref_today,
                    )
                    ops_due += len(parsed["due"])
                    ops_upcoming += len(parsed["upcoming"])
                except OSError:
                    pass

        latest_arch = _latest_archive_date(repo_path) if (repo_exists and repo_path is not None) else None
        archive_age_days = (ref_today - date.fromisoformat(latest_arch)).days if latest_arch else None

        clarity_script = str(entry.get("clarity_script") or "").strip()
        clarity_ok = bool(repo_exists and repo_path is not None and (repo_path / clarity_script).is_file()) if clarity_script else None

        if status_filter == "all" or status == status_filter:
            if is_active:
                if not repo_raw:
                    findings.append(_finding("RED", "missing_repo_field", domain, "活跃站未配置 `repo` 本地路径"))
                elif not repo_exists:
                    findings.append(_finding("RED", "missing_repo_dir", domain, f"配置的仓库目录不存在: {repo_path}"))
                if not ga4_id:
                    findings.append(_finding("RED", "missing_ga4_mapping", domain, "缺少 GA4 Property ID（`sites.json` 与 `claude-seo/google-api.json` 均未配置）"))
                if repo_exists:
                    for wf in missing_wfs:
                        findings.append(_finding("YELLOW", "missing_workflow", domain, f"缺少预期 workflow: `.github/workflows/{wf}`"))
                    if configured_log and not (repo_path / configured_log).is_file():  # type: ignore[operator]
                        findings.append(_finding("YELLOW", "missing_configured_ops_log", domain, f"配置的台账文件不存在: `{configured_log}`"))
                    elif not ops_log_rel:
                        findings.append(_finding("YELLOW", "missing_ops_log", domain, f"未找到运营台账（推荐 `{UNIFIED_OPS_LOG}`）"))
                    elif ops_log_rel != UNIFIED_OPS_LOG and not configured_log:
                        findings.append(_finding("INFO", "legacy_ops_log", domain, f"当前使用旧台账路径 `{ops_log_rel}`（推荐统一为 `{UNIFIED_OPS_LOG}`）"))
                    if clarity_script and not clarity_ok:
                        findings.append(_finding("YELLOW", "missing_clarity_script", domain, f"配置的 Clarity 脚本不存在: `{clarity_script}`"))
                    if "seo-weekly-report.yml" in expected_wfs:
                        if latest_arch is None:
                            findings.append(_finding("YELLOW", "missing_archive", domain, "未找到 `reports/archive/YYYY-MM-DD/` 归档目录（请检查周报或执行 `git pull`）"))
                        elif archive_age_days is not None and archive_age_days > stale_days:
                            findings.append(_finding("YELLOW", "stale_archive", domain, f"最新归档为 `{latest_arch}`（已过期 {archive_age_days} 天 > {stale_days} 天，可能需要 `git pull` 或检查 Actions）"))
            elif repo_raw and not repo_exists:
                findings.append(_finding("INFO", "inactive_repo_missing", domain, f"非活跃站（{status}）本地目录不存在: {repo_path}"))

            in_backlinks = None if backlink_projects is None else (domain in backlink_projects)
            site_rows.append({
                "domain": domain,
                "status": status,
                "archetype": str(entry.get("archetype") or ""),
                "monetization": infer_monetization(entry),
                "stack": str(entry.get("stack") or ""),
                "repo": str(repo_path) if repo_path else "",
                "repo_exists": repo_exists,
                "ga4_property_id": ga4_id,
                "gsc": str(entry.get("gsc") or cs_meta.get("gsc") or ""),
                "expected_workflows": expected_wfs,
                "present_workflows": present_wfs,
                "missing_workflows": missing_wfs,
                "ops_log": ops_log_rel,
                "ops_due": ops_due,
                "ops_upcoming": ops_upcoming,
                "latest_archive": latest_arch,
                "archive_age_days": archive_age_days,
                "in_backlinks": in_backlinks,
            })

    for resolved_repo, domains in sorted(registered_repo_paths.items(), key=lambda x: str(x[0])):
        if len(domains) > 1:
            findings.append(_finding("YELLOW", "duplicate_repo", ", ".join(domains), f"多个站点指向同一仓库目录: {resolved_repo}"))

    # Cross-source drift checks (always evaluated against full registered_domains)
    for dom in sorted(claude_props):
        if dom not in registered_domains and dom not in ignored_domains:
            findings.append(_finding("YELLOW", "unregistered_claude_seo_site", dom, "存在于 `claude-seo/google-api.json`，但未登记在 `sites.json`"))

    if backlink_projects is not None:
        for dom, active in sorted(backlink_projects.items()):
            if active and dom not in registered_domains and dom not in ignored_domains:
                findings.append(_finding("YELLOW", "unregistered_backlink_project", dom, "存在于外链库（活跃项目），但未登记在 `sites.json`"))

    if repos_dir is not None and repos_dir.is_dir():
        for repo_info in _scan_unregistered_seo_repos(repos_dir, set(registered_repo_paths.keys())):
            if repo_info["name"] in ignored_repos or repo_info["path"] in ignored_repos:
                continue
            wfs_str = ", ".join(repo_info["workflows"])
            findings.append(_finding("YELLOW", "unregistered_repo_with_seo", repo_info["name"], f"本地仓库含 `seo-infra` workflow（{wfs_str}）但未登记在 `sites.json`: {repo_info['path']}"))

    if legacy_sites is not None:
        for dom, meta in sorted(legacy_sites.items()):
            if dom not in registered_domains:
                if dom in ignored_domains:
                    continue
                findings.append(_finding("INFO", "legacy_seo_project_only", dom, "仅存在于旧 `seo-project/config.json`，未登记在 `sites.json`（如已暂停可忽略或记为 `paused`）"))
            else:
                cur_ga4 = registered_ga4.get(dom, "")
                old_ga4 = meta.get("ga4_property_id", "")
                if cur_ga4 and old_ga4 != cur_ga4:
                    findings.append(_finding("INFO", "legacy_ga4_drift", dom, f"旧 `seo-project/config.json` 的 GA4 ID 为 `{old_ga4 or '空'}`，当前真源为 `{cur_ga4}`"))

    sev_rank = {"RED": 0, "YELLOW": 1, "INFO": 2}
    findings.sort(key=lambda f: (sev_rank.get(f["severity"], 9), f["site"], f["code"]))
    site_rows.sort(key=lambda s: (0 if s["status"] == "active" else 1, s["domain"]))

    summary = {
        "total_registered": len(registered_domains),
        "shown": len(site_rows),
        "active": sum(1 for s in site_rows if s["status"] == "active"),
        "inactive": sum(1 for s in site_rows if s["status"] != "active"),
        "ignored_domains": len(ignored_domains),
        "ignored_repos": len({str(r).strip() for r in (top_data.get("ignore") or {}).get("repos") or [] if str(r).strip()}),
        "red": sum(1 for f in findings if f["severity"] == "RED"),
        "yellow": sum(1 for f in findings if f["severity"] == "YELLOW"),
        "info": sum(1 for f in findings if f["severity"] == "INFO"),
    }

    return {
        "generated_on": ref_today.isoformat(),
        "registry_path": str(registry_path),
        "summary": summary,
        "sites": site_rows,
        "findings": findings,
    }


def format_markdown_audit(report: dict[str, Any], include_backlinks: bool = False) -> str:
    s = report["summary"]
    ignore_note = f"（已忽略域名 `{s['ignored_domains']}` / 仓库 `{s['ignored_repos']}`）" if (s.get("ignored_domains") or s.get("ignored_repos")) else ""
    lines = [
        f"# 站群注册表一致性巡检 ({report['generated_on']})",
        "",
        f"- **注册表**：`{report['registry_path']}`",
        f"- **站点数**：共 `{s['shown']}`（活跃 `{s['active']}` / 非活跃 `{s['inactive']}`）{ignore_note}",
        f"- **发现项**：🔴 `{s['red']}` · 🟡 `{s['yellow']}` · ℹ️ `{s['info']}`",
        "",
    ]

    if report["sites"]:
        headers = ["域名", "状态", "类型", "变现", "GA4 ID", "Workflow", "台账", "最新归档", "待复盘"]
        if include_backlinks:
            headers.append("外链库")
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("| " + " | ".join(["---"] * len(headers)) + " |")
        for row in report["sites"]:
            wf_total = len(row["expected_workflows"])
            wf_ok = len(row["present_workflows"])
            wf_cell = "—" if wf_total == 0 else (f"✅ {wf_ok}/{wf_total}" if wf_ok == wf_total else f"⚠️ {wf_ok}/{wf_total}")
            log_cell = row["ops_log"] or ("❌ 缺失" if row["status"] == "active" else "—")
            if row["latest_archive"]:
                arch_cell = f"{row['latest_archive']} ({row['archive_age_days']}d)"
            else:
                arch_cell = "—"
            rem_cell = f"🔴{row['ops_due']}" if row["ops_due"] else "0"
            if row["ops_upcoming"]:
                rem_cell += f" / ⏳{row['ops_upcoming']}"
            cells = [
                f"`{row['domain']}`",
                row["status"],
                row["archetype"] or "—",
                row["monetization"],
                f"`{row['ga4_property_id']}`" if row["ga4_property_id"] else "❌",
                wf_cell,
                log_cell,
                arch_cell,
                rem_cell,
            ]
            if include_backlinks:
                cells.append("✅" if row["in_backlinks"] else "—")
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")

    if not report["findings"]:
        lines.append("✅ 未发现配置漂移或缺失项。")
    else:
        lines.append("## 发现项")
        lines.append("")
        icon = {"RED": "🔴", "YELLOW": "🟡", "INFO": "ℹ️"}
        for f in report["findings"]:
            target = "全局" if f["site"] == "*" else f"`{f['site']}`"
            lines.append(f"- {icon.get(f['severity'], '•')} **{f['severity']}** `{f['code']}` · {target} — {f['message']}")

    return "\n".join(lines)


def format_markdown_list(report: dict[str, Any]) -> str:
    lines = [
        "| 域名 | 状态 | 类型 | 变现 | 技术栈 | GA4 ID | 仓库 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in report["sites"]:
        repo_cell = f"✅ `{row['repo']}`" if row["repo_exists"] else (f"❌ `{row['repo']}`" if row["repo"] else "—")
        ga4_cell = f"`{row['ga4_property_id']}`" if row["ga4_property_id"] else "—"
        lines.append(
            f"| `{row['domain']}` | {row['status']} | {row['archetype'] or '—'} | "
            f"{row['monetization']} | {row['stack'] or '—'} | "
            f"{ga4_cell} | {repo_cell} |"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Multi-site registry loader & read-only consistency auditor.")
    p.add_argument("command", nargs="?", choices=["audit", "list"], default="audit", help="Subcommand (default: audit)")
    p.add_argument("--sites-config", help="Path to sites.json (default: $SEO_SITES_CONFIG or ~/.config/site-ops/sites.json)")
    p.add_argument("--claude-seo-config", help="Path to claude-seo google-api.json (default: ~/.config/claude-seo/google-api.json; pass '' to disable)")
    p.add_argument("--backlinks-db", help="Optional path to backlink-platform backlinks.db (read-only)")
    p.add_argument("--repos-dir", help="Optional directory containing local site repos to detect unregistered SEO workflows")
    p.add_argument("--seo-project-config", help="Optional legacy seo-project/config.json (reads only domains & GA4 IDs)")
    p.add_argument("--status", choices=["all", *VALID_STATUSES], default="all", help="Filter sites by status (default: all)")
    p.add_argument("--stale-days", type=int, default=10, help="Archive freshness threshold in days (default: 10)")
    p.add_argument("--today", help="Override reference date YYYY-MM-DD (for tests)")
    p.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format (default: markdown)")
    p.add_argument("--strict", action="store_true", help="Exit 1 if any RED finding is present (audit only)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.stale_days < 0:
        print("错误: --stale-days 必须 >= 0", file=sys.stderr)
        return 2

    ref_today: date | None = None
    if args.today:
        try:
            ref_today = date.fromisoformat(args.today)
        except ValueError:
            print(f"错误: --today 须为 YYYY-MM-DD，收到: {args.today}", file=sys.stderr)
            return 2

    reg_path = resolve_registry_path(args.sites_config)
    if args.claude_seo_config is None:
        cs_path: Path | None = DEFAULT_CLAUDE_SEO_CONFIG
    elif args.claude_seo_config == "":
        cs_path = None
    else:
        cs_path = Path(args.claude_seo_config).expanduser()

    bl_path = Path(args.backlinks_db).expanduser() if args.backlinks_db else None
    repos_dir = Path(args.repos_dir).expanduser() if args.repos_dir else None
    legacy_path = Path(args.seo_project_config).expanduser() if args.seo_project_config else None

    try:
        report = audit_registry(
            reg_path,
            claude_seo_path=cs_path,
            backlinks_db_path=bl_path if args.command == "audit" else None,
            repos_dir=repos_dir if args.command == "audit" else None,
            seo_project_config_path=legacy_path if args.command == "audit" else None,
            status_filter=args.status,
            stale_days=args.stale_days,
            today=ref_today,
        )
    except (RegistryError, sqlite3.Error) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    if args.command == "list":
        if args.format == "json":
            print(json.dumps({"registry_path": report["registry_path"], "sites": report["sites"]}, ensure_ascii=False, indent=2))
        else:
            print(format_markdown_list(report))
        return 0

    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_markdown_audit(report, include_backlinks=bl_path is not None and bl_path.is_file()))

    if args.strict and report["summary"]["red"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
