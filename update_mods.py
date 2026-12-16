#!/usr/bin/env python3
"""Download and update Battle Brothers (or any game's) mods from GitHub and Nexus Mods.

Usage examples:
    ./update_mods.py hardened mods.txt
    ./update_mods.py hardened --url https://github.com/MSUTeam/MSU
    ./update_mods.py hardened mods.txt --dry-run
    NEXUS_API_KEY=... ./update_mods.py hardened mods.txt
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

USER_AGENT = "battle-brothers-mod-updater/1.0"
MANIFEST_FILENAME = ".mod-updater.json"
ARCHIVE_EXTENSIONS = {".zip", ".7z", ".rar"}

GIT_EXCLUDED_DIRS = {
    "tests",
    "test",
    "docs",
    "doc",
    "unpacked",
    "unpacked_brushes",
    "__pycache__",
}
GIT_EXCLUDED_ROOT_FILE_PATTERNS = (
    "readme*",
    "license*",
    "copying*",
    "changelog*",
    "makefile*",
    "*.md",
    "*.sublime-project",
    "*.sublime-workspace",
    "*.ps1",
    "*.sh",
    "*.bat",
    "*.py",
    "*.pl",
)

NEXUS_EXCLUDED_CATEGORY_IDS = {4, 6, 7}  # OLD_VERSION, DELETED, ARCHIVED
NEXUS_EXCLUDED_CATEGORY_NAMES = {"OLD_VERSION", "ARCHIVED", "DELETED", "REMOVED"}

GITHUB_URL_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/"
    r"(?P<owner>[^/]+)/(?P<repo>[^/?#]+?)(?:\.git)?"
    r"(?:"
    r"/releases(?:/(?:latest|tag/(?P<tag>[^/?#]+)))?"
    r"|/tree/(?P<tree_ref>[^/?#]+)(?:/(?P<subpath>[^?#]+?))?"
    r")?"
    r"/?(?:[?#].*)?$",
    re.IGNORECASE,
)

NEXUS_URL_RE = re.compile(
    r"^https?://(?:www\.)?nexusmods\.com/"
    r"(?P<game>[^/]+)/mods/(?P<mod_id>\d+)"
    r"(?:/[^?#]*)?(?:[?#].*)?$",
    re.IGNORECASE,
)


class ModUpdaterError(Exception):
    """Expected operational error for a single mod entry."""


class NexusPremiumRequiredError(ModUpdaterError):
    """Raised when Nexus Mods denies direct API download (HTTP 403 for free accounts)."""

    def __init__(self, message: str, manual_url: str) -> None:
        super().__init__(message)
        self.manual_url = manual_url


@dataclass(frozen=True)
class ModEntry:
    url: str
    pattern: str | None = None

    @property
    def key(self) -> str:
        if self.pattern:
            return f"{self.url} | {self.pattern}"
        return self.url


@dataclass(frozen=True)
class RemoteFile:
    filename: str
    download_url: str | None
    remote_id: str
    size_bytes: int | None = None
    updated_at: str | None = None


@dataclass
class ResolvedMod:
    provider: str  # "github" | "github-git" | "nexus"
    label: str
    version: str
    files: list[RemoteFile]
    notes: list[str] = field(default_factory=list)
    # Nexus-specific metadata for deferred download_link.json lookup
    nexus_game: str | None = None
    nexus_mod_id: str | None = None
    nexus_file_id: int | None = None
    manual_url: str | None = None
    # Git-clone fallback metadata for GitHub repos without release assets
    git_repo_url: str | None = None
    git_ref: str | None = None
    git_subpath: str | None = None


def parse_mod_list_lines(
    lines: list[str],
    *,
    expect_name_prefix: bool = True,
) -> list[ModEntry]:
    """Parse mod list lines into ModEntry objects.

    When expect_name_prefix is True (the mod list file format), each non-empty,
    non-comment line has the form:
        <mod_name> <url> [glob_pattern] [# comment]
    where the first whitespace-delimited word (<mod_name>) is ignored.

    When expect_name_prefix is False (used for --url CLI arguments), each line
    has the form:
        <url> [glob_pattern] [# comment]
    """
    entries: list[ModEntry] = []
    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Strip inline comments preceded by whitespace
        line = re.sub(r"\s+#.*$", "", line).strip()
        if not line:
            continue

        if expect_name_prefix:
            parts = line.split(None, 2)
            if len(parts) < 2:
                raise ModUpdaterError(
                    f"Line {line_no}: expected '<mod_name> <url> [glob_pattern]', got: {raw_line.strip()!r}"
                )
            url = parts[1].strip()
            pattern = parts[2].strip() if len(parts) > 2 else None
        else:
            parts = line.split(None, 1)
            url = parts[0].strip()
            pattern = parts[1].strip() if len(parts) > 1 else None

        if pattern is not None:
            if len(pattern) >= 2 and pattern[0] == pattern[-1] and pattern[0] in {'"', "'"}:
                pattern = pattern[1:-1]
            if not pattern:
                pattern = None

        entries.append(ModEntry(url=url, pattern=pattern))
    return entries


def parse_mod_url(url: str) -> tuple[str, dict[str, str | None]]:
    """Classify a mod URL as 'github' or 'nexus' and extract identifiers."""
    m = GITHUB_URL_RE.match(url.strip())
    if m:
        tag = m.group("tag")
        if tag is not None:
            tag = urllib.parse.unquote(tag)
        tree_ref = m.group("tree_ref")
        if tree_ref is not None:
            tree_ref = urllib.parse.unquote(tree_ref)
        subpath = m.group("subpath")
        if subpath is not None:
            subpath = urllib.parse.unquote(subpath).strip("/")
            if not subpath:
                subpath = None
            elif any(part in {"", ".", ".."} for part in Path(subpath).parts):
                raise ModUpdaterError(f"Invalid GitHub subpath in URL: {url}")
        return "github", {
            "owner": m.group("owner"),
            "repo": m.group("repo"),
            "tag": tag,
            "tree_ref": tree_ref,
            "subpath": subpath,
        }

    m = NEXUS_URL_RE.match(url.strip())
    if m:
        return "nexus", {
            "game": m.group("game").lower(),
            "mod_id": m.group("mod_id"),
        }

    raise ModUpdaterError(
        f"Unsupported URL (expected a github.com repo/release or nexusmods.com mod URL): {url}"
    )


def sanitize_filename(name: str) -> str:
    """Ensure a remote filename cannot escape the target directory."""
    safe = Path(name).name.strip()
    if not safe or safe in {".", ".."}:
        raise ModUpdaterError(f"Invalid remote filename: {name!r}")
    return safe


def format_size(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "unknown size"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{num_bytes} B"


class HttpClient:
    """Thin stdlib HTTP wrapper to make networking easy to configure and test."""

    def __init__(self, timeout: float = 60.0) -> None:
        self.timeout = timeout

    def get_json(self, url: str, headers: dict[str, str] | None = None) -> Any:
        req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            raise self._enrich_http_error(exc, body) from exc
        except urllib.error.URLError as exc:
            raise ModUpdaterError(f"Network error fetching {url}: {exc.reason}") from exc
        except TimeoutError as exc:
            raise ModUpdaterError(f"Timed out fetching {url}") from exc
        except json.JSONDecodeError as exc:
            raise ModUpdaterError(f"Invalid JSON returned from {url}: {exc}") from exc

    def download_file(
        self,
        url: str,
        dest_path: Path,
        headers: dict[str, str] | None = None,
    ) -> int:
        """Download a URL atomically to dest_path, returning bytes written."""
        req_headers = {"User-Agent": USER_AGENT}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers, method="GET")

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{dest_path.name}.",
            suffix=".tmp",
            dir=dest_path.parent,
        )
        tmp_path = Path(tmp_name)
        total = 0
        try:
            with os.fdopen(fd, "wb") as out_file:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        out_file.write(chunk)
                        total += len(chunk)
            os.replace(tmp_path, dest_path)
            return total
        except urllib.error.HTTPError as exc:
            tmp_path.unlink(missing_ok=True)
            raise ModUpdaterError(f"HTTP {exc.code} downloading {url}: {exc.reason}") from exc
        except urllib.error.URLError as exc:
            tmp_path.unlink(missing_ok=True)
            raise ModUpdaterError(f"Network error downloading {url}: {exc.reason}") from exc
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _enrich_http_error(exc: urllib.error.HTTPError, body: str) -> urllib.error.HTTPError:
        # Attach parsed body message for downstream handlers while preserving HTTPError
        exc.parsed_body = body  # type: ignore[attr-defined]
        return exc


class GitClient:
    """Thin git subprocess wrapper for repos without GitHub release assets."""

    def __init__(self, timeout: float = 120.0) -> None:
        self.timeout = timeout

    def _run_git(self, args: list[str]) -> str:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        try:
            proc = subprocess.run(
                ["git", *args],
                check=False,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                env=env,
            )
        except FileNotFoundError as exc:
            raise ModUpdaterError("git is required to clone repositories without releases.") from exc
        except subprocess.TimeoutExpired as exc:
            raise ModUpdaterError(f"git command timed out: git {' '.join(args)}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
            raise ModUpdaterError(f"git {' '.join(args[:2])} failed: {detail}")
        return proc.stdout

    def get_remote_commit(self, repo_url: str, ref: str | None = None) -> str:
        """Resolve the latest commit SHA of a branch/tag or HEAD via git ls-remote."""
        if ref:
            out = self._run_git(
                ["ls-remote", "--", repo_url, f"refs/heads/{ref}", f"refs/tags/{ref}^{{}}", f"refs/tags/{ref}", ref]
            )
            # Prefer peeled tag or branch match over unpeeled annotated tag
            lines = [ln.split("\t", 1) for ln in out.splitlines() if "\t" in ln]
            if not lines:
                raise ModUpdaterError(f"Git ref {ref!r} not found in {repo_url}")
            for sha, refname in lines:
                if refname == f"refs/heads/{ref}" or refname == f"refs/tags/{ref}^{{}}":
                    return sha.strip()
            return lines[0][0].strip()

        out = self._run_git(["ls-remote", "--", repo_url, "HEAD"])
        for line in out.splitlines():
            if "\t" in line:
                return line.split("\t", 1)[0].strip()
        raise ModUpdaterError(f"Could not determine HEAD commit for {repo_url}")

    def clone_repo(self, repo_url: str, dest_dir: Path, ref: str | None = None) -> None:
        cmd = ["clone", "--depth", "1"]
        if ref:
            cmd.extend(["--branch", ref])
        cmd.extend(["--", repo_url, str(dest_dir)])
        self._run_git(cmd)


def parse_makefile_sources(source_dir: Path) -> list[Path] | None:
    """If source_dir/Makefile declares 'SOURCES = ...', return those existing paths."""
    makefile = source_dir / "Makefile"
    if not makefile.is_file():
        return None
    try:
        text = makefile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    for line in text.splitlines():
        m = re.match(r"^\s*SOURCES\s*:?=\s*(.+)$", line)
        if not m:
            continue
        raw_val = re.sub(r"#.*$", "", m.group(1)).strip()
        if not raw_val or "$" in raw_val:
            return None
        resolved_root = source_dir.resolve()
        paths: list[Path] = []
        for token in raw_val.split():
            candidate = (source_dir / token).resolve()
            try:
                candidate.relative_to(resolved_root)
            except ValueError:
                return None
            if not candidate.exists():
                return None
            paths.append(candidate)
        return paths if paths else None
    return None


def _is_excluded_root_file(name: str) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatch(low, pat) for pat in GIT_EXCLUDED_ROOT_FILE_PATTERNS)


def build_zip_from_directory(source_dir: Path, dest_path: Path) -> int:
    """Package a cloned mod directory into a Battle Brothers zip archive atomically."""
    if not source_dir.is_dir():
        raise ModUpdaterError(f"Cloned mod directory not found: {source_dir}")

    resolved_root = source_dir.resolve()
    makefile_sources = parse_makefile_sources(source_dir)

    files_to_pack: list[tuple[Path, str]] = []

    def collect_path(p: Path) -> None:
        if p.is_file():
            rel = p.resolve().relative_to(resolved_root).as_posix()
            files_to_pack.append((p, rel))
        elif p.is_dir():
            for root, dirs, filenames in os.walk(p):
                dirs[:] = sorted(
                    d for d in dirs if not d.startswith(".") and d.lower() != "__pycache__"
                )
                for fn in sorted(filenames):
                    if fn.startswith("."):
                        continue
                    fp = Path(root) / fn
                    rel = fp.resolve().relative_to(resolved_root).as_posix()
                    files_to_pack.append((fp, rel))

    if makefile_sources is not None:
        for item in makefile_sources:
            collect_path(item)
    else:
        for child in sorted(source_dir.iterdir(), key=lambda c: c.name):
            if child.name.startswith("."):
                continue
            if child.is_dir():
                if child.name.lower() in GIT_EXCLUDED_DIRS:
                    continue
                collect_path(child)
            elif child.is_file():
                if _is_excluded_root_file(child.name):
                    continue
                collect_path(child)

    if not files_to_pack:
        raise ModUpdaterError(f"No mod files found to package in {source_dir}")

    files_to_pack.sort(key=lambda item: item[1])
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest_path.name}.",
        suffix=".tmp",
        dir=dest_path.parent,
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path, arcname in files_to_pack:
                zf.write(file_path, arcname=arcname)
        os.replace(tmp_path, dest_path)
        return dest_path.stat().st_size
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _extract_error_message(exc: urllib.error.HTTPError) -> str:
    body = getattr(exc, "parsed_body", "") or ""
    if body:
        try:
            data = json.loads(body)
            if isinstance(data, dict) and data.get("message"):
                return str(data["message"])
        except json.JSONDecodeError:
            pass
    return exc.reason or f"HTTP {exc.code}"


def _versioned_asset_stem(name: str) -> str:
    """Normalize version numbers in an asset filename so multiple versions group together."""
    return re.sub(r"v?\d+(?:\.\d+)+", "<ver>", name.lower())


def _asset_version_sort_key(asset: dict[str, Any]) -> tuple[tuple[int, ...], str, int]:
    name = str(asset.get("name") or "")
    nums = tuple(int(n) for n in re.findall(r"\d+", name))
    updated = str(asset.get("updated_at") or "")
    aid = int(asset.get("id") or 0)
    return (nums, updated, aid)


def _dedupe_versioned_assets(assets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """If a single release attaches multiple versions of the same file, keep only the newest."""
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for a in assets:
        stem = _versioned_asset_stem(str(a.get("name") or ""))
        if stem not in groups:
            groups[stem] = []
            order.append(stem)
        groups[stem].append(a)
    result: list[dict[str, Any]] = []
    for stem in order:
        group = groups[stem]
        if len(group) == 1:
            result.append(group[0])
        else:
            result.append(max(group, key=_asset_version_sort_key))
    return result


def resolve_github_mod(
    client: HttpClient,
    owner: str,
    repo: str,
    tag: str | None,
    pattern: str | None,
    github_token: str | None = None,
    include_prereleases: bool = False,
    tree_ref: str | None = None,
    subpath: str | None = None,
    git_client: GitClient | None = None,
) -> ResolvedMod:
    git = git_client if git_client is not None else GitClient()
    notes: list[str] = []

    def resolve_via_git(note: str | None = None) -> ResolvedMod:
        if note:
            notes.append(note)
        repo_url = f"https://github.com/{owner}/{repo}.git"
        ref = tree_ref or tag
        commit_sha = git.get_remote_commit(repo_url, ref=ref)
        short_sha = commit_sha[:7]
        base_name = Path(subpath).name if subpath else repo
        filename = sanitize_filename(f"{base_name}-{short_sha}.zip")
        label = f"{owner}/{repo}/{subpath}" if subpath else f"{owner}/{repo}"
        remote_file = RemoteFile(
            filename=filename,
            download_url=None,
            remote_id=commit_sha,
            size_bytes=None,
            updated_at=commit_sha,
        )
        return ResolvedMod(
            provider="github-git",
            label=label,
            version=f"git:{short_sha}",
            files=[remote_file],
            notes=notes,
            git_repo_url=repo_url,
            git_ref=ref,
            git_subpath=subpath,
        )

    if tree_ref is not None:
        return resolve_via_git()

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    release: dict[str, Any] | None = None
    releases_cache: list[dict[str, Any]] | None = None

    def fetch_all_published_releases() -> list[dict[str, Any]]:
        nonlocal releases_cache
        if releases_cache is not None:
            return releases_cache
        list_url = f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=30"
        releases = client.get_json(list_url, headers=headers)
        if not isinstance(releases, list):
            raise ModUpdaterError(f"Unexpected GitHub releases response for {owner}/{repo}")
        releases_cache = [rel for rel in releases if not rel.get("draft")]
        return releases_cache

    def fetch_latest_published_release() -> dict[str, Any] | None:
        published = fetch_all_published_releases()
        if not published:
            return None
        return published[0]

    def match_assets(rel: dict[str, Any], pat: str) -> list[dict[str, Any]]:
        return [
            a
            for a in (rel.get("assets") or [])
            if fnmatch.fnmatch(str(a.get("name", "")).lower(), pat.lower())
        ]

    try:
        if tag:
            quoted_tag = urllib.parse.quote(tag, safe="")
            url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{quoted_tag}"
            try:
                release = client.get_json(url, headers=headers)
            except urllib.error.HTTPError as exc:
                if exc.code == 404 and not pattern:
                    return resolve_via_git(
                        note=f"No GitHub release found for tag {tag}; will clone repository and package as zip."
                    )
                raise
        elif include_prereleases:
            release = fetch_latest_published_release()
        else:
            url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
            try:
                release = client.get_json(url, headers=headers)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    release = fetch_latest_published_release()
                    if release is not None and release.get("prerelease"):
                        notes.append("No stable release found; using latest pre-release.")
                else:
                    raise

        if release is None:
            if pattern:
                raise ModUpdaterError(
                    f"No published releases found for GitHub repo {owner}/{repo} to match pattern {pattern!r}."
                )
            return resolve_via_git(
                note="No GitHub releases found; will clone repository and package as zip."
            )

        assets = release.get("assets") or []

        if pattern:
            matched = match_assets(release, pattern)
            # For multi-mod / multi-patch repos (e.g. bbros_mod_patches), search recent
            # releases if the latest release doesn't contain an asset matching pattern.
            if not matched and not tag:
                published = fetch_all_published_releases()
                candidates = (
                    published
                    if include_prereleases
                    else [r for r in published if not r.get("prerelease")] or published
                )
                for candidate in candidates:
                    cand_matches = match_assets(candidate, pattern)
                    if cand_matches:
                        release = candidate
                        assets = candidate.get("assets") or []
                        matched = cand_matches
                        break
            if not matched:
                available = ", ".join(str(a.get("name", "")) for a in assets) or "(none)"
                raise ModUpdaterError(
                    f"No GitHub assets in {owner}/{repo} ({release.get('tag_name')}) matched pattern "
                    f"{pattern!r}. Latest release assets: {available}"
                )
            matched = _dedupe_versioned_assets(matched)
        else:
            if not assets:
                return resolve_via_git(
                    note=(
                        f"GitHub release {release.get('tag_name', '?')} has no uploaded assets; "
                        "will clone repository and package as zip."
                    )
                )
            archives = [
                a
                for a in assets
                if Path(str(a.get("name", ""))).suffix.lower() in ARCHIVE_EXTENSIONS
            ]
            matched = _dedupe_versioned_assets(archives if archives else list(assets))
            if len(matched) > 1:
                names = ", ".join(str(a.get("name", "")) for a in matched)
                notes.append(
                    f"Multiple release assets matched ({names}); add a glob pattern after the URL to pick specific file(s)."
                )
    except urllib.error.HTTPError as exc:
        msg = _extract_error_message(exc)
        if exc.code == 403 and exc.headers and exc.headers.get("X-RateLimit-Remaining") == "0":
            reset = exc.headers.get("X-RateLimit-Reset")
            hint = " Set GITHUB_TOKEN to raise the GitHub API rate limit."
            if reset and reset.isdigit():
                wait_min = max(1, int((int(reset) - time.time()) // 60))
                hint = f" Resets in ~{wait_min} min.{hint}"
            raise ModUpdaterError(f"GitHub API rate limit exceeded for {owner}/{repo}.{hint}") from exc
        if exc.code == 404:
            raise ModUpdaterError(f"GitHub repo or release not found: {owner}/{repo} ({msg})") from exc
        raise ModUpdaterError(f"GitHub API error ({exc.code}) for {owner}/{repo}: {msg}") from exc

    remote_files: list[RemoteFile] = []
    for asset in matched:
        filename = sanitize_filename(str(asset["name"]))
        remote_files.append(
            RemoteFile(
                filename=filename,
                download_url=str(asset["browser_download_url"]),
                remote_id=str(asset["id"]),
                size_bytes=int(asset["size"]) if asset.get("size") is not None else None,
                updated_at=str(asset.get("updated_at") or ""),
            )
        )

    tag_name = str(release.get("tag_name") or release.get("name") or release.get("id"))
    return ResolvedMod(
        provider="github",
        label=f"{owner}/{repo}",
        version=tag_name,
        files=remote_files,
        notes=notes,
    )


def _is_nexus_file_active(file_info: dict[str, Any]) -> bool:
    cat_id = file_info.get("category_id")
    cat_name = str(file_info.get("category_name") or "").upper()
    if cat_id in NEXUS_EXCLUDED_CATEGORY_IDS:
        return False
    if cat_name in NEXUS_EXCLUDED_CATEGORY_NAMES:
        return False
    return True


def _nexus_sort_key(file_info: dict[str, Any]) -> tuple[int, int]:
    ts = int(file_info.get("uploaded_timestamp") or 0)
    fid = int(file_info.get("file_id") or 0)
    return (ts, fid)


def resolve_nexus_mod(
    client: HttpClient,
    game: str,
    mod_id: str,
    pattern: str | None,
    nexus_api_key: str | None,
) -> ResolvedMod:
    if not nexus_api_key:
        raise ModUpdaterError(
            "NEXUS_API_KEY is required for Nexus Mods links. "
            "Get your personal API key at https://www.nexusmods.com/users/myaccount?tab=api "
            "and pass --nexus-api-key or export NEXUS_API_KEY."
        )

    headers = {"apikey": nexus_api_key}
    files_url = f"https://api.nexusmods.com/v1/games/{game}/mods/{mod_id}/files.json"
    try:
        payload = client.get_json(files_url, headers=headers)
    except urllib.error.HTTPError as exc:
        msg = _extract_error_message(exc)
        if exc.code == 401:
            raise ModUpdaterError(f"Nexus Mods API rejected API key (401): {msg}") from exc
        if exc.code == 429:
            raise ModUpdaterError(f"Nexus Mods API rate limit exceeded (429): {msg}") from exc
        if exc.code == 404:
            raise ModUpdaterError(f"Nexus Mods entry not found: {game}/mods/{mod_id} ({msg})") from exc
        raise ModUpdaterError(
            f"Nexus Mods API error ({exc.code}) for {game}/mods/{mod_id}: {msg}"
        ) from exc

    all_files = payload.get("files") if isinstance(payload, dict) else None
    if not isinstance(all_files, list) or not all_files:
        raise ModUpdaterError(f"No files found for Nexus mod {game}/mods/{mod_id}")

    active_files = [f for f in all_files if _is_nexus_file_active(f)]
    if not active_files:
        raise ModUpdaterError(f"No active (non-archived) files found for Nexus mod {game}/mods/{mod_id}")

    notes: list[str] = []
    if pattern:
        pat_low = pattern.lower()
        matched = [
            f
            for f in active_files
            if fnmatch.fnmatch(str(f.get("file_name", "")).lower(), pat_low)
            or fnmatch.fnmatch(str(f.get("name", "")).lower(), pat_low)
        ]
        if not matched:
            available = ", ".join(
                f"{f.get('name')} ({f.get('file_name')})" for f in active_files
            )
            raise ModUpdaterError(
                f"No active Nexus files for {game}/mods/{mod_id} matched pattern {pattern!r}. "
                f"Available files: {available}"
            )
        chosen = max(matched, key=_nexus_sort_key)
    else:
        main_files = [
            f
            for f in active_files
            if f.get("category_id") == 1 or str(f.get("category_name") or "").upper() == "MAIN"
        ]
        candidates = main_files if main_files else active_files
        if len(candidates) == 1:
            chosen = candidates[0]
        else:
            primary = [f for f in candidates if f.get("is_primary")]
            if len(primary) == 1:
                chosen = primary[0]
            else:
                chosen = max(candidates, key=_nexus_sort_key)
            others = [
                str(f.get("file_name") or f.get("name"))
                for f in candidates
                if f.get("file_id") != chosen.get("file_id")
            ]
            notes.append(
                f"Multiple MAIN files found; selected {chosen.get('file_name')}. "
                f"Other candidates: {', '.join(others)} (add a glob pattern to pick a different file)."
            )

    file_id = int(chosen["file_id"])
    filename = sanitize_filename(str(chosen["file_name"]))
    version = str(chosen.get("version") or chosen.get("mod_version") or file_id)
    size_bytes: int | None = None
    if isinstance(chosen.get("size_in_bytes"), int) and chosen["size_in_bytes"] > 0:
        size_bytes = chosen["size_in_bytes"]

    manual_url = f"https://www.nexusmods.com/{game}/mods/{mod_id}?tab=files&file_id={file_id}"
    remote_file = RemoteFile(
        filename=filename,
        download_url=None,  # fetched on-demand via download_link.json
        remote_id=str(file_id),
        size_bytes=size_bytes,
        updated_at=str(chosen.get("uploaded_timestamp") or ""),
    )

    display_name = str(chosen.get("name") or f"{game}/{mod_id}")
    return ResolvedMod(
        provider="nexus",
        label=f"nexus:{game}/{mod_id} ({display_name})",
        version=version,
        files=[remote_file],
        notes=notes,
        nexus_game=game,
        nexus_mod_id=mod_id,
        nexus_file_id=file_id,
        manual_url=manual_url,
    )


def fetch_nexus_download_url(
    client: HttpClient,
    game: str,
    mod_id: str,
    file_id: int,
    nexus_api_key: str,
    manual_url: str,
) -> str:
    url = (
        f"https://api.nexusmods.com/v1/games/{game}/mods/{mod_id}"
        f"/files/{file_id}/download_link.json"
    )
    try:
        mirrors = client.get_json(url, headers={"apikey": nexus_api_key})
    except urllib.error.HTTPError as exc:
        msg = _extract_error_message(exc)
        if exc.code == 403:
            raise NexusPremiumRequiredError(
                f"Direct Nexus Mods API download requires a Premium account ({msg}).",
                manual_url=manual_url,
            ) from exc
        raise ModUpdaterError(
            f"Nexus Mods download_link error ({exc.code}) for {game}/mods/{mod_id} file {file_id}: {msg}"
        ) from exc

    if isinstance(mirrors, list):
        for mirror in mirrors:
            if isinstance(mirror, dict):
                uri = mirror.get("URI") or mirror.get("uri") or mirror.get("url")
                if uri:
                    return str(uri)

    raise ModUpdaterError(
        f"Nexus Mods returned no usable download mirror for {game}/mods/{mod_id} file {file_id}"
    )


def load_manifest(manifest_path: Path) -> dict[str, Any]:
    if not manifest_path.exists():
        return {"version": 1, "entries": {}}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"version": 1, "entries": {}}


def save_manifest(manifest_path: Path, manifest: dict[str, Any]) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{manifest_path.name}.",
        suffix=".tmp",
        dir=manifest_path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_path, manifest_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _remote_file_signature(rf: RemoteFile) -> dict[str, Any]:
    return {
        "filename": rf.filename,
        "remote_id": rf.remote_id,
        "size_bytes": rf.size_bytes,
        "updated_at": rf.updated_at,
    }


def _file_exists_and_matches(target_dir: Path, rf: RemoteFile) -> bool:
    path = target_dir / rf.filename
    if not path.is_file():
        return False
    if rf.size_bytes is not None:
        try:
            if path.stat().st_size != rf.size_bytes:
                return False
        except OSError:
            return False
    return True


def is_up_to_date(
    target_dir: Path,
    resolved: ResolvedMod,
    prev_record: dict[str, Any] | None,
) -> tuple[bool, bool]:
    """Return (up_to_date, adopted_existing).

    - up_to_date: True if no download is needed.
    - adopted_existing: True if the matching file(s) already existed on disk before
      being tracked in the manifest (so the manifest can be updated without downloading).
    """
    current_sigs = [_remote_file_signature(rf) for rf in resolved.files]

    if prev_record is not None:
        prev_sigs = prev_record.get("files") or []
        if (
            prev_record.get("version") == resolved.version
            and prev_sigs == current_sigs
            and all(_file_exists_and_matches(target_dir, rf) for rf in resolved.files)
        ):
            return True, False
        return False, False

    # First time tracking this entry: if exact target file(s) are already on disk, adopt them.
    if resolved.files and all(_file_exists_and_matches(target_dir, rf) for rf in resolved.files):
        return True, True

    return False, False


def _filenames_owned_by_other_entries(manifest: dict[str, Any], current_key: str) -> set[str]:
    owned: set[str] = set()
    for key, rec in manifest.get("entries", {}).items():
        if key == current_key or not isinstance(rec, dict):
            continue
        for f in rec.get("files") or []:
            if isinstance(f, dict) and f.get("filename"):
                owned.add(str(f["filename"]))
    return owned


def update_mods(
    entries: list[ModEntry],
    target_dir: Path,
    *,
    client: HttpClient | None = None,
    git_client: GitClient | None = None,
    nexus_api_key: str | None = None,
    github_token: str | None = None,
    include_prereleases: bool = False,
    force: bool = False,
    keep_old: bool = False,
    dry_run: bool = False,
    open_browser: bool = False,
    stream: Any = None,
) -> dict[str, Any]:
    """Resolve and download the latest versions of all mod entries into target_dir."""
    out = stream if stream is not None else sys.stdout
    http = client if client is not None else HttpClient()
    git = git_client if git_client is not None else GitClient()

    if not dry_run:
        target_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = target_dir / MANIFEST_FILENAME
    manifest = load_manifest(manifest_path)

    summary: dict[str, Any] = {
        "downloaded": [],
        "up_to_date": [],
        "manual": [],
        "errors": [],
        "removed_old": [],
    }

    for entry in entries:
        try:
            provider, info = parse_mod_url(entry.url)
            if provider == "github":
                resolved = resolve_github_mod(
                    http,
                    owner=str(info["owner"]),
                    repo=str(info["repo"]),
                    tag=info["tag"],
                    pattern=entry.pattern,
                    github_token=github_token,
                    include_prereleases=include_prereleases,
                    tree_ref=info["tree_ref"],
                    subpath=info["subpath"],
                    git_client=git,
                )
            else:
                resolved = resolve_nexus_mod(
                    http,
                    game=str(info["game"]),
                    mod_id=str(info["mod_id"]),
                    pattern=entry.pattern,
                    nexus_api_key=nexus_api_key,
                )
        except ModUpdaterError as exc:
            print(f"[ERROR]      {entry.url}: {exc}", file=out)
            summary["errors"].append({"url": entry.url, "error": str(exc)})
            continue

        for note in resolved.notes:
            print(f"[NOTE]       {resolved.label}: {note}", file=out)

        prev_record = manifest.get("entries", {}).get(entry.key)
        prev_version = prev_record.get("version") if isinstance(prev_record, dict) else None
        up_to_date, adopted = is_up_to_date(target_dir, resolved, prev_record)

        if up_to_date and not force:
            file_list = ", ".join(rf.filename for rf in resolved.files)
            tag_label = "[ADOPTED]   " if adopted else "[UP-TO-DATE]"
            print(f"{tag_label} {resolved.label} ({resolved.version}) -> {file_list}", file=out)
            summary["up_to_date"].append(
                {"url": entry.url, "label": resolved.label, "version": resolved.version}
            )
            if adopted and not dry_run:
                manifest["entries"][entry.key] = {
                    "url": entry.url,
                    "pattern": entry.pattern,
                    "provider": resolved.provider,
                    "label": resolved.label,
                    "version": resolved.version,
                    "files": [_remote_file_signature(rf) for rf in resolved.files],
                }
                save_manifest(manifest_path, manifest)
            continue

        version_desc = (
            f"{prev_version} -> {resolved.version}"
            if prev_version and prev_version != resolved.version
            else resolved.version
        )

        if dry_run:
            if resolved.provider == "github-git":
                file_list = ", ".join(f"{rf.filename} (clone & zip)" for rf in resolved.files)
            else:
                file_list = ", ".join(
                    f"{rf.filename} ({format_size(rf.size_bytes)})" for rf in resolved.files
                )
            print(f"[WOULD GET]  {resolved.label} ({version_desc}) -> {file_list}", file=out)
            summary["downloaded"].append(
                {
                    "url": entry.url,
                    "label": resolved.label,
                    "version": resolved.version,
                    "files": [rf.filename for rf in resolved.files],
                }
            )
            continue

        downloaded_names: list[str] = []
        failed_download = False

        if resolved.provider == "github-git":
            assert resolved.git_repo_url is not None
            rf = resolved.files[0]
            dest_path = target_dir / rf.filename
            try:
                with tempfile.TemporaryDirectory(prefix="mod_clone_") as tmp_clone:
                    clone_dir = Path(tmp_clone) / "repo"
                    git.clone_repo(resolved.git_repo_url, clone_dir, ref=resolved.git_ref)
                    src_dir = clone_dir / resolved.git_subpath if resolved.git_subpath else clone_dir
                    if not src_dir.is_dir():
                        raise ModUpdaterError(
                            f"Subpath {resolved.git_subpath!r} not found in {resolved.git_repo_url}"
                        )
                    written = build_zip_from_directory(src_dir, dest_path)
            except ModUpdaterError as exc:
                print(f"[ERROR]      {resolved.label} ({rf.filename}): {exc}", file=out)
                summary["errors"].append({"url": entry.url, "error": str(exc)})
                failed_download = True
            else:
                downloaded_names.append(rf.filename)
                print(
                    f"[PACKAGED]   {resolved.label} ({version_desc}) -> {rf.filename} ({format_size(written)})",
                    file=out,
                )
        else:
            # Prepare download URLs (for Nexus Mods, request download_link.json now)
            try:
                download_plan: list[tuple[RemoteFile, str]] = []
                for rf in resolved.files:
                    if resolved.provider == "nexus":
                        assert resolved.nexus_game and resolved.nexus_mod_id and resolved.nexus_file_id
                        assert nexus_api_key and resolved.manual_url
                        dl_url = fetch_nexus_download_url(
                            http,
                            game=resolved.nexus_game,
                            mod_id=resolved.nexus_mod_id,
                            file_id=resolved.nexus_file_id,
                            nexus_api_key=nexus_api_key,
                            manual_url=resolved.manual_url,
                        )
                    else:
                        assert rf.download_url is not None
                        dl_url = rf.download_url
                    download_plan.append((rf, dl_url))
            except NexusPremiumRequiredError as exc:
                print(
                    f"[MANUAL]     {resolved.label} ({version_desc}) -> {resolved.files[0].filename}\n"
                    f"             {exc}\n"
                    f"             Download page: {exc.manual_url}",
                    file=out,
                )
                summary["manual"].append(
                    {
                        "url": entry.url,
                        "label": resolved.label,
                        "version": resolved.version,
                        "filename": resolved.files[0].filename,
                        "manual_url": exc.manual_url,
                    }
                )
                if open_browser:
                    webbrowser.open(exc.manual_url)
                continue
            except ModUpdaterError as exc:
                print(f"[ERROR]      {resolved.label}: {exc}", file=out)
                summary["errors"].append({"url": entry.url, "error": str(exc)})
                continue

            # Download each file atomically
            for rf, dl_url in download_plan:
                dest_path = target_dir / rf.filename
                try:
                    written = http.download_file(dl_url, dest_path)
                except ModUpdaterError as exc:
                    print(f"[ERROR]      {resolved.label} ({rf.filename}): {exc}", file=out)
                    summary["errors"].append({"url": entry.url, "error": str(exc)})
                    failed_download = True
                    break
                downloaded_names.append(rf.filename)
                print(
                    f"[DOWNLOADED] {resolved.label} ({version_desc}) -> {rf.filename} ({format_size(written)})",
                    file=out,
                )

        if failed_download:
            continue

        # Remove superseded files from the previous version of this entry
        if not keep_old and isinstance(prev_record, dict):
            new_names = set(downloaded_names)
            other_owned = _filenames_owned_by_other_entries(manifest, entry.key)
            for old_f in prev_record.get("files") or []:
                old_name = str(old_f.get("filename") or "") if isinstance(old_f, dict) else ""
                if old_name and old_name not in new_names and old_name not in other_owned:
                    old_path = target_dir / old_name
                    if old_path.is_file():
                        old_path.unlink()
                        print(f"[REMOVED]    old file: {old_name}", file=out)
                        summary["removed_old"].append(old_name)

        manifest["entries"][entry.key] = {
            "url": entry.url,
            "pattern": entry.pattern,
            "provider": resolved.provider,
            "label": resolved.label,
            "version": resolved.version,
            "files": [_remote_file_signature(rf) for rf in resolved.files],
        }
        save_manifest(manifest_path, manifest)
        summary["downloaded"].append(
            {
                "url": entry.url,
                "label": resolved.label,
                "version": resolved.version,
                "files": downloaded_names,
            }
        )

    print("", file=out)
    action_verb = "Would download" if dry_run else "Downloaded"
    print(
        f"Summary: {action_verb} {len(summary['downloaded'])}, "
        f"up-to-date {len(summary['up_to_date'])}, "
        f"manual {len(summary['manual'])}, "
        f"removed old {len(summary['removed_old'])}, "
        f"errors {len(summary['errors'])}.",
        file=out,
    )
    if summary["manual"]:
        print("\nManual Nexus Mods downloads needed (free account):", file=out)
        for item in summary["manual"]:
            print(f"  - {item['label']} ({item['version']}): {item['manual_url']}", file=out)

    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Download and keep Battle Brothers mods up to date from GitHub releases "
            "and Nexus Mods links."
        ),
        epilog=(
            "Mod list file format: '<mod_name> <url> [glob_pattern]' per line. "
            "The first word (<mod_name>) is ignored so you can label each mod with underscores. "
            "Blank lines and # comments are ignored.\n\n"
            "Environment variables:\n"
            "  NEXUS_API_KEY   Personal Nexus Mods API key (required for nexusmods.com links)\n"
            "  GITHUB_TOKEN    Optional GitHub token to raise API rate limits (also reads GH_TOKEN)"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "target_dir",
        type=Path,
        help="Target directory to download mod archives into (created if missing).",
    )
    parser.add_argument(
        "mod_list",
        nargs="?",
        help="Path to a text file with mod URLs (use '-' to read from stdin).",
    )
    parser.add_argument(
        "-f",
        "--file",
        dest="file_opt",
        help="Alternative flag to specify the mod list file.",
    )
    parser.add_argument(
        "-u",
        "--url",
        dest="urls",
        action="append",
        default=[],
        help="Pass a mod URL directly (can be repeated; supports '<url> <glob_pattern>').",
    )
    parser.add_argument(
        "--nexus-api-key",
        default=os.environ.get("NEXUS_API_KEY"),
        help="Nexus Mods API key (defaults to $NEXUS_API_KEY).",
    )
    parser.add_argument(
        "--github-token",
        default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
        help="GitHub token (defaults to $GITHUB_TOKEN or $GH_TOKEN).",
    )
    parser.add_argument(
        "--include-prereleases",
        action="store_true",
        help="Include GitHub pre-releases when looking for the latest version.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download mods even if the latest version is already present.",
    )
    parser.add_argument(
        "--keep-old",
        action="store_true",
        help="Do not delete previous version archives when a mod updates.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check for updates without downloading or modifying any files.",
    )
    parser.add_argument(
        "--open-browser",
        action="store_true",
        help="Open manual download pages in the browser for Nexus Mods links that need manual download.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="HTTP request timeout in seconds (default: 60).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    list_path = args.file_opt or args.mod_list
    if args.file_opt and args.mod_list:
        parser.error("Specify the mod list either positionally or with --file, not both.")

    file_lines: list[str] = []
    if list_path:
        if list_path == "-":
            file_lines.extend(sys.stdin.read().splitlines())
        else:
            p = Path(list_path)
            if not p.is_file():
                parser.error(f"Mod list file not found: {p}")
            file_lines.extend(p.read_text(encoding="utf-8").splitlines())

    if not file_lines and not args.urls:
        parser.error("Provide a mod list file (positional or --file) and/or --url entries.")

    entries: list[ModEntry] = []
    try:
        if file_lines:
            entries.extend(parse_mod_list_lines(file_lines, expect_name_prefix=True))
        if args.urls:
            entries.extend(parse_mod_list_lines(args.urls, expect_name_prefix=False))
    except ModUpdaterError as exc:
        parser.error(str(exc))

    if not entries:
        print("No mod URLs found in input.")
        return 0

    client = HttpClient(timeout=args.timeout)
    summary = update_mods(
        entries,
        args.target_dir,
        client=client,
        nexus_api_key=args.nexus_api_key,
        github_token=args.github_token,
        include_prereleases=args.include_prereleases,
        force=args.force,
        keep_old=args.keep_old,
        dry_run=args.dry_run,
        open_browser=args.open_browser,
    )
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
