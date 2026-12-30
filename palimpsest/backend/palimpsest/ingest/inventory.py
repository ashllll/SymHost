from __future__ import annotations

import hashlib
import json
import os
import socket
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from palimpsest.core.config import get_settings

EXCLUDED_PARTS = {
    ".lark-cli",
    "auth_login_scopes",
    "node_modules",
    ".git",
    "secrets",
    "secret",
    "credentials",
}
SENSITIVE_EXACT_FILENAMES = {"auth.json", "auth.jsonl", "tokens.json", "tokens.jsonl", "oauth.json", "oauth.jsonl"}
SENSITIVE_FILENAME_TOKENS = (
    "auth_token",
    "access_token",
    "refresh_token",
    "id_token",
    "api_key",
    "credential",
    "secret",
)


@dataclass(slots=True)
class SourceSpec:
    name: str
    kind: str
    root: Path
    glob: str = "*.jsonl"
    ingestable: bool = True
    coverage_gap: str | None = None
    host: str | None = None


@dataclass(slots=True)
class SourceInventory:
    name: str
    kind: str
    root: str
    exists: bool
    file_count: int
    bytes_total: int
    oldest_mtime: int | None
    newest_mtime: int | None
    schema_keys: list[str]
    host: str
    ingestable: bool
    coverage_gap: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _local_orca_brain_dirs(home: Path) -> list[tuple[str, Path]]:
    roots: list[Path] = []
    appdata = os.getenv("APPDATA", "").strip()
    if appdata:
        roots.append(Path(appdata) / "orca" / "agy-sessions")
    roots.extend(
        [
            home / "AppData" / "Roaming" / "orca" / "agy-sessions",
            home / "Library" / "Application Support" / "orca" / "agy-sessions",
            home / ".config" / "orca" / "agy-sessions",
        ]
    )
    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for base in roots:
        try:
            if not base.is_dir():
                continue
            for sess in sorted(base.iterdir(), key=lambda x: x.name):
                b_dir = sess / "brain"
                if not b_dir.is_dir():
                    continue
                real_k = str(b_dir.resolve())
                if real_k not in seen:
                    seen.add(real_k)
                    sname = sess.name
                    if len(sname) > 40:
                        sname = f"{sname[:28]}_{hashlib.sha1(sname.encode('utf-8')).hexdigest()[:10]}"
                    out.append((f"antigravity_orca_{sname}", b_dir))
        except OSError:
            continue
    return out


def default_sources() -> list[SourceSpec]:
    home = Path.home()
    settings = get_settings()
    sources_root = settings.data_root / "sources"
    explicit_ag = os.getenv("PALIMPSEST_ANTIGRAVITY_BRAIN_DIR", "").strip()
    specs = [
        SourceSpec(
            "claude",
            "claude_code_jsonl",
            Path(os.getenv("PALIMPSEST_CLAUDE_PROJECTS_DIR", str(home / ".claude" / "projects"))).expanduser(),
        ),
        SourceSpec(
            "codex",
            "codex_sessions_jsonl",
            Path(os.getenv("PALIMPSEST_CODEX_SESSIONS_DIR", str(home / ".codex" / "sessions"))).expanduser(),
        ),
        SourceSpec(
            "codex_archived",
            "codex_sessions_jsonl",
            Path(os.getenv("PALIMPSEST_CODEX_ARCHIVED_DIR", str(home / ".codex" / "archived_sessions"))).expanduser(),
        ),
        SourceSpec(
            "antigravity",
            "antigravity_jsonl",
            Path(explicit_ag or str(home / ".gemini" / "antigravity" / "brain")).expanduser(),
            glob="transcript.jsonl",
        ),
        SourceSpec(
            "metabot",
            "sqlite_row_archive",
            sources_root / "metabot",
        ),
        SourceSpec(
            "feishu",
            "feishu_message_archive",
            sources_root / "feishu",
        ),
        SourceSpec(
            "metabot_metadata",
            "metabot_session_metadata_json",
            Path(os.getenv("PALIMPSEST_METABOT_HOME", str(home / ".metabot"))).expanduser(),
            glob="sessions-*.json",
            ingestable=False,
            coverage_gap="metadata_only_not_transcript",
        ),
    ]

    if not explicit_ag:
        for orca_name, orca_bdir in _local_orca_brain_dirs(home):
            specs.append(
                SourceSpec(
                    orca_name,
                    "antigravity_jsonl",
                    orca_bdir,
                    glob="transcript.jsonl",
                )
            )

    if archive_dir := os.getenv("PALIMPSEST_LOG_ARCHIVE_DIR", "").strip():
        specs.append(SourceSpec("log_archive", "archived_logs", Path(archive_dir).expanduser()))

    from palimpsest.ingest.remote import parse_remote_hosts

    known_aliases: set[str] = set()
    for remote in parse_remote_hosts(settings.remote_hosts):
        known_aliases.add(remote.alias)
        mirror = sources_root / "remote" / remote.alias
        remote_host = f"{remote.alias}.local"
        specs.extend(
            [
                SourceSpec(
                    f"{remote.alias}_claude",
                    "claude_code_jsonl",
                    mirror / "claude",
                    host=remote_host,
                ),
                SourceSpec(
                    f"{remote.alias}_codex",
                    "codex_sessions_jsonl",
                    mirror / "codex",
                    host=remote_host,
                ),
                SourceSpec(
                    f"{remote.alias}_antigravity",
                    "antigravity_jsonl",
                    mirror / "antigravity",
                    glob="transcript.jsonl",
                    host=remote_host,
                ),
            ]
        )

    remotes_dir = sources_root / "remote"
    if remotes_dir.is_dir():
        for child in sorted(remotes_dir.iterdir(), key=lambda x: x.name):
            if not child.is_dir() or child.name.startswith(".") or child.name in known_aliases:
                continue
            alias = child.name
            remote_host = f"{alias}.local"
            specs.extend(
                [
                    SourceSpec(f"{alias}_claude", "claude_code_jsonl", child / "claude", host=remote_host),
                    SourceSpec(f"{alias}_codex", "codex_sessions_jsonl", child / "codex", host=remote_host),
                    SourceSpec(
                        f"{alias}_antigravity",
                        "antigravity_jsonl",
                        child / "antigravity",
                        glob="transcript.jsonl",
                        host=remote_host,
                    ),
                ]
            )

    return specs


def is_safe_transcript_path(path: Path) -> bool:
    lower_parts = {part.lower() for part in path.parts}
    if lower_parts & EXCLUDED_PARTS:
        return False
    fname = path.name.lower()
    if fname in SENSITIVE_EXACT_FILENAMES:
        return False
    return not any(token in fname for token in SENSITIVE_FILENAME_TOKENS)


def iter_source_files(spec: SourceSpec) -> list[Path]:
    if not spec.root.exists():
        return []
    files = [
        path
        for path in spec.root.rglob(spec.glob)
        if path.is_file() and is_safe_transcript_path(path)
    ]
    return sorted(files)


def schema_keys(path: Path) -> list[str]:
    try:
        with path.open("rb") as handle:
            for line in handle:
                if not line.strip():
                    continue
                record = json.loads(line)
                if isinstance(record, dict):
                    return sorted(record.keys())
                return []
    except Exception:
        return []
    return []


def inventory_sources(specs: list[SourceSpec] | None = None) -> list[SourceInventory]:
    rows: list[SourceInventory] = []
    local_host = socket.gethostname()
    for spec in specs or default_sources():
        files = iter_source_files(spec)
        mtimes = [int(path.stat().st_mtime) for path in files]
        size = sum(path.stat().st_size for path in files)
        rows.append(
            SourceInventory(
                name=spec.name,
                kind=spec.kind,
                root=str(spec.root),
                exists=spec.root.exists(),
                file_count=len(files),
                bytes_total=size,
                oldest_mtime=min(mtimes) if mtimes else None,
                newest_mtime=max(mtimes) if mtimes else None,
                schema_keys=schema_keys(files[0]) if files else [],
                host=spec.host or local_host,
                ingestable=spec.ingestable,
                coverage_gap=spec.coverage_gap if spec.root.exists() else "root_missing",
            )
        )
    return rows
