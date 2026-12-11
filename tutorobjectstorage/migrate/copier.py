"""Copy existing Open edX files into the plugin's object storage.

This module runs INSIDE the migration job (the Open edX image), not on the
host: `tutor {local,k8s} do objectstorage-migrate` embeds its source in the
job script and pipes it to `python -`. So it must stay self-contained: the
standard library plus boto3 (always present in the Open edX image), no
Django, no tutor, and no imports from this package.

The job receives:
- the plan (non-secret: buckets, source roots, flags, extra rules) as JSON
  in the OBJSTORAGE_MIGRATE_PLAN environment variable;
- destination credentials in AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY;
- source MinIO credentials (endpoint reader only) in
  OBJSTORAGE_MIGRATE_MINIO_ACCESS_KEY / OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY.

Behaviour:
1. Readers walk the sources (directory trees, a MinIO FS-mode data dir, or
   a running MinIO through the S3 API) and yield source objects.
2. A rule table (first match wins) maps each object to a destination
   bucket/key, or skips it with a reason.
3. The diff uses only bucket listings: an object is copied iff it is
   missing at the destination or the source is newer than the destination's
   LastModified. This also means a destination object written by Open edX
   after an early cutover is never overwritten.
4. Uploads run in a thread pool; with --verify every planned object is
   re-read from both sides and compared by MD5. --verify-only compares
   without copying anything, so it is safe after the switch: an object Open
   edX deleted since then is reported, never copied back.
5. The report goes to stdout. The process exits non-zero on any failure.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import typing as t
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

PLAN_ENV = "OBJSTORAGE_MIGRATE_PLAN"
MINIO_ACCESS_KEY_ENV = "OBJSTORAGE_MIGRATE_MINIO_ACCESS_KEY"
MINIO_SECRET_KEY_ENV = "OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY"

# Logical bucket names, resolved to real names through plan["buckets"].
BUCKET_KEYS = (
    "BUCKET",
    "FILE_UPLOAD",
    "VIDEO_UPLOAD",
    "GRADES",
    "OPENEDX_LEARNING",
    "IMPORT_EXPORT",
    "DISCOVERY",
    "LIVEDEPS",
)


def bucket_config_key(logical: str) -> str:
    """BUCKET -> OBJSTORAGE_BUCKET_NAME, GRADES -> OBJSTORAGE_GRADES_BUCKET_NAME."""
    if logical == "BUCKET":
        return "OBJSTORAGE_BUCKET_NAME"
    return f"OBJSTORAGE_{logical}_BUCKET_NAME"


FILESYSTEM_SOURCES = ("media", "media-private", "ora2", "discovery")
RULE_SOURCES = FILESYSTEM_SOURCES + ("minio",)
RULE_KINDS = ("", "gzip", "ora2")
RULE_FIELDS = {
    "source",
    "src_bucket",
    "match",
    "action",
    "bucket",
    "strip",
    "prefix",
    "kind",
    "reason",
    "warn",
    "flag",
}
CATCH_ALL_FLAG = "catch-all"
# User metadata set on every object the copier uploads. --verify uses it to
# tell its own copies from objects Open edX rewrote after the copy.
MIGRATED_MARKER = "objstorage-migrated"
MINIO_META_DIR = ".minio.sys"

BUCKET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
# Per-object report lines kept for printing; the counts are always exact.
MAX_REPORT_LINES = 500

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_PREFLIGHT = 2


class PreflightError(Exception):
    """A problem found before copying anything; the job exits with 2."""


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

_PII = "personal data, one-shot input already consumed"
_SKIPPED_IMPORT = "temporary import upload"
_CACHE = "block-structure cache (regenerated on demand)"
_LIVEDEPS = "livedeps archive (private; rebuild with `do livedeps`)"
_RETIREMENT = "user retirement CSV (" + _PII + ")"
_ROOT_CSV = "top-level CSV: cohort / bulk-enrollment / account-recovery (" + _PII + ")"
_STAGING = "clipboard staging file (temporary)"
_SGA = "edx-sga student submission, stays in the public bucket as before"

BUILTIN_RULES: list[dict[str, t.Any]] = [
    # --- filesystem: MEDIA_ROOT -------------------------------------------
    {"source": "media", "match": ["block-v1:*/**", "i4x:*/**"], "action": "skip",
     "reason": _CACHE},
    {"source": "media", "match": ["olx_import/**", "library_restore/**"],
     "action": "skip", "reason": _SKIPPED_IMPORT},
    {"source": "media", "match": ["livedeps/**"], "action": "skip",
     "reason": _LIVEDEPS, "warn": True},
    {"source": "media", "match": ["bulk_user_retirement_files/**"],
     "action": "skip", "reason": _RETIREMENT, "warn": True},
    {"source": "media", "match": ["*.csv"], "action": "skip",
     "reason": _ROOT_CSV, "warn": True},
    {"source": "media", "match": ["staged-content-temp/**"], "action": "skip",
     "reason": _STAGING},
    {"source": "media", "match": ["user_tasks/**", "course_metadata_export/**"],
     "action": "copy", "bucket": "IMPORT_EXPORT", "kind": "gzip"},
    {"source": "media", "match": ["grades/**"], "action": "copy",
     "bucket": "GRADES", "prefix": "openedx/media/"},
    {"source": "media",
     "match": ["profile-images/**", "video-images/**", "video-transcripts/**"],
     "action": "copy", "bucket": "BUCKET", "prefix": "openedx/media/"},
    {"source": "media", "match": ["*/*/edx_sga/**", "*/*/edx_sga_zipped/**"],
     "action": "copy", "bucket": "BUCKET", "flag": _SGA},
    {"source": "media", "match": ["**"], "action": "copy", "bucket": "BUCKET",
     "flag": CATCH_ALL_FLAG},
    # --- filesystem: private media ----------------------------------------
    {"source": "media-private", "match": ["openedx-learning/**"],
     "action": "copy", "bucket": "OPENEDX_LEARNING", "strip": "openedx-learning/"},
    {"source": "media-private", "match": ["**"], "action": "skip",
     "reason": "unknown private media (not routed to any bucket)", "warn": True},
    # --- filesystem: ORA2 (<bucket dir>/<prefix>/<key>/{content,metadata.json})
    {"source": "ora2", "match": ["*/**/content"], "action": "copy",
     "bucket": "FILE_UPLOAD", "kind": "ora2"},
    {"source": "ora2", "match": ["*/**/metadata.json"], "action": "skip",
     "reason": "ORA2 metadata (used for Content-Type)"},
    {"source": "ora2", "match": ["**"], "action": "skip",
     "reason": "unexpected file in the ORA2 tree", "warn": True},
    # --- filesystem: discovery --------------------------------------------
    {"source": "discovery", "match": ["**"], "action": "copy",
     "bucket": "DISCOVERY"},
    # --- MinIO (keys already in S3 layout) --------------------------------
    {"source": "minio", "src_bucket": "BUCKET",
     "match": ["block-v1:*/**", "i4x:*/**"], "action": "skip", "reason": _CACHE},
    {"source": "minio", "src_bucket": "BUCKET",
     "match": ["olx_import/**", "library_restore/**"], "action": "skip",
     "reason": _SKIPPED_IMPORT},
    {"source": "minio", "src_bucket": "BUCKET", "match": ["livedeps/**"],
     "action": "skip", "reason": _LIVEDEPS, "warn": True},
    {"source": "minio", "src_bucket": "BUCKET",
     "match": ["bulk_user_retirement_files/**"], "action": "skip",
     "reason": _RETIREMENT, "warn": True},
    {"source": "minio", "src_bucket": "BUCKET", "match": ["*.csv"],
     "action": "skip", "reason": _ROOT_CSV, "warn": True},
    {"source": "minio", "src_bucket": "BUCKET",
     "match": ["staged-content-temp/**"], "action": "skip", "reason": _STAGING},
    {"source": "minio", "src_bucket": "BUCKET",
     "match": ["user_tasks/**", "course_metadata_export/**"], "action": "copy",
     "bucket": "IMPORT_EXPORT", "kind": "gzip"},
    {"source": "minio", "src_bucket": "BUCKET",
     "match": ["*/*/edx_sga/**", "*/*/edx_sga_zipped/**"], "action": "copy",
     "bucket": "BUCKET", "flag": _SGA},
    {"source": "minio", "src_bucket": "BUCKET", "match": ["**"],
     "action": "copy", "bucket": "BUCKET", "flag": CATCH_ALL_FLAG},
    {"source": "minio", "src_bucket": "*", "match": ["**"], "action": "copy",
     "bucket": "="},
]  # fmt: skip


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a path glob: `**` spans directories, `*` and `?` don't."""
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.DOTALL)


@dataclass
class Rule:
    source: str
    match: list[str]
    action: str
    src_bucket: str = "*"
    bucket: str = ""
    strip: str = ""
    prefix: str = ""
    kind: str = ""
    reason: str = ""
    warn: bool = False
    flag: str = ""
    regexes: list[re.Pattern[str]] = field(default_factory=list, repr=False)

    def matches(self, source: str, src_bucket: str, rel: str, real: str = "") -> bool:
        if self.source != source:
            return False
        # src_bucket: "*", a logical name (BUCKET, GRADES...) or a real name.
        if source == "minio" and self.src_bucket not in ("*", src_bucket, real):
            return False
        return any(regex.match(rel) for regex in self.regexes)


def validate_rule(raw: t.Any, where: str) -> list[str]:
    """Return a list of problems with one rule definition (empty if valid)."""
    if not isinstance(raw, dict):
        return [f"{where}: must be a mapping, got {type(raw).__name__}"]
    problems = []
    unknown = set(raw) - RULE_FIELDS
    if unknown:
        problems.append(f"{where}: unknown fields {sorted(unknown)}")
    if raw.get("source") not in RULE_SOURCES:
        problems.append(f"{where}: source must be one of {list(RULE_SOURCES)}")
    match = raw.get("match")
    if isinstance(match, str):
        match = [match]
    if not match or not all(isinstance(m, str) and m for m in match):
        problems.append(f"{where}: match must be a non-empty glob or list of globs")
    action = raw.get("action")
    if action not in ("copy", "skip"):
        problems.append(f"{where}: action must be 'copy' or 'skip'")
    if action == "copy":
        bucket = raw.get("bucket")
        allowed = BUCKET_KEYS + (("=",) if raw.get("source") == "minio" else ())
        if bucket not in allowed:
            problems.append(f"{where}: bucket must be one of {list(allowed)}")
    src_bucket = raw.get("src_bucket", "*")
    if (
        src_bucket != "*"
        and src_bucket not in BUCKET_KEYS
        and not BUCKET_NAME_RE.match(str(src_bucket))
    ):
        problems.append(
            f"{where}: src_bucket must be '*', one of {BUCKET_KEYS} or a MinIO "
            "bucket name"
        )
    if raw.get("kind", "") not in RULE_KINDS:
        problems.append(f"{where}: kind must be one of {list(RULE_KINDS)}")
    for key in ("strip", "prefix", "reason", "flag"):
        if not isinstance(raw.get(key, ""), str):
            problems.append(f"{where}: {key} must be a string")
    return problems


def build_rules(extra: t.Sequence[t.Any] = ()) -> list[Rule]:
    """Extra (operator) rules first, then the built-in table."""
    rules = []
    for index, raw in enumerate(list(extra) + BUILTIN_RULES):
        where = f"EXTRA_RULES[{index}]" if index < len(extra) else "built-in rule"
        problems = validate_rule(raw, where)
        if problems:
            raise PreflightError("; ".join(problems))
        match = raw["match"]
        if isinstance(match, str):
            match = [match]
        rule = Rule(
            source=raw["source"],
            match=list(match),
            action=raw["action"],
            src_bucket=raw.get("src_bucket", "*"),
            bucket=raw.get("bucket", ""),
            strip=raw.get("strip", ""),
            prefix=raw.get("prefix", ""),
            kind=raw.get("kind", ""),
            reason=raw.get("reason", ""),
            warn=bool(raw.get("warn", False)),
            flag=raw.get("flag", ""),
        )
        rule.regexes = [glob_to_regex(m) for m in rule.match]
        rules.append(rule)
    return rules


# ---------------------------------------------------------------------------
# Source objects and readers
# ---------------------------------------------------------------------------


@dataclass
class SourceObject:
    """One object to consider. `rel` is relative to its source root/bucket."""

    source: str  # media | media-private | ora2 | discovery | minio
    rel: str
    size: int
    mtime: float
    src_bucket: str = ""  # real bucket name (minio only)
    path: str = ""  # local file, for file-based readers
    headers: dict[str, t.Any] = field(default_factory=dict)  # from source metadata


class Reader(t.Protocol):
    description: str  # printed in the report: where the copy reads from

    def iter_objects(self) -> t.Iterator[SourceObject]: ...

    def open(self, obj: SourceObject) -> t.BinaryIO: ...

    def stat(self, obj: SourceObject) -> tuple[int, float] | None: ...


def _walk_files(root: str) -> t.Iterator[tuple[str, os.stat_result]]:
    """Yield (relative path, stat) for regular files, never following links."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue  # vanished while walking
            if not os.path.isfile(full) or os.path.islink(full):
                continue
            yield os.path.relpath(full, root).replace(os.sep, "/"), st


class FilesystemReader:
    """A directory tree: MEDIA_ROOT, private media, ORA2 root, discovery."""

    def __init__(self, source: str, root: str) -> None:
        self.source = source
        self.root = root
        self.description = f"{source}: files in {root}"

    def iter_objects(self) -> t.Iterator[SourceObject]:
        for rel, st in _walk_files(self.root):
            yield SourceObject(
                source=self.source,
                rel=rel,
                size=st.st_size,
                mtime=st.st_mtime,
                path=os.path.join(self.root, rel),
            )

    def open(self, obj: SourceObject) -> t.BinaryIO:
        return open(obj.path, "rb")

    def stat(self, obj: SourceObject) -> tuple[int, float] | None:
        try:
            st = os.stat(obj.path)
        except OSError:
            return None
        return st.st_size, st.st_mtime


def detect_minio_format(root: str) -> str:
    """Return "fs" or "xl" for a MinIO data dir, or raise PreflightError.

    format.json is root-only (mode 600) on Linux volumes, and the job runs as
    the unprivileged `app` user, so fall back to the readable layout: xl
    data stores every object as a directory holding `xl.meta`.
    """
    meta = os.path.join(root, MINIO_META_DIR)
    if not os.path.isdir(meta):
        raise PreflightError(
            f"{root} is not a MinIO data dir (no {MINIO_META_DIR}/). Check "
            "OBJSTORAGE_MIGRATE_MINIO_DATA_PATH (local) or "
            "OBJSTORAGE_MIGRATE_K8S_MINIO_VOLUME (k8s)."
        )
    try:
        with open(os.path.join(meta, "format.json"), encoding="utf-8") as f:
            fmt = str(json.load(f).get("format", ""))
        return "fs" if fmt == "fs" else "xl"
    except PermissionError:
        pass
    except (OSError, ValueError):
        pass
    for name in sorted(os.listdir(root)):
        bucket_dir = os.path.join(root, name)
        if name == MINIO_META_DIR or not os.path.isdir(bucket_dir):
            continue
        for _dirpath, _dirnames, filenames in os.walk(bucket_dir):
            if "xl.meta" in filenames:
                return "xl"
    return "fs"


XL_FORMAT_MESSAGE = (
    "This MinIO data dir uses the newer xl format, written by a MinIO release "
    "from late 2022 or later (only a custom MINIO_DOCKER_IMAGE produces it; "
    "no tutor-minio release does). It can't be read as plain files. Either "
    "point the migration at a MinIO server that still serves this data "
    "(tutor config save --set OBJSTORAGE_MIGRATE_MINIO_ENDPOINT=http://minio:9000) "
    "or copy it manually with rclone / mc mirror, then run "
    "`do objectstorage-verify`. Do NOT change MINIO_DOCKER_IMAGE to get "
    "here: a newer MinIO refuses FS-mode data."
)


def _fs_json_headers(path: str) -> dict[str, t.Any]:
    """Headers from MinIO's per-object fs.json, in boto3 ExtraArgs form."""
    try:
        with open(path, encoding="utf-8") as f:
            meta = json.load(f).get("meta") or {}
    except (OSError, ValueError):
        return {}
    headers: dict[str, t.Any] = {}
    names = {
        "content-type": "ContentType",
        "content-encoding": "ContentEncoding",
        "cache-control": "CacheControl",
        "content-disposition": "ContentDisposition",
        "content-language": "ContentLanguage",
    }
    user_meta = {}
    for key, value in meta.items():
        lower = key.lower()
        if lower in names and value:
            headers[names[lower]] = value
        elif lower.startswith("x-amz-meta-"):
            user_meta[lower[len("x-amz-meta-") :]] = value
    if user_meta:
        headers["Metadata"] = user_meta
    return headers


class MinioFilesReader:
    """A MinIO FS-mode data dir: every object is a plain file."""

    def __init__(self, root: str, buckets: t.Iterable[str]) -> None:
        self.root = root
        self.buckets = list(buckets)
        self.description = f"minio: data dir {root} (fs format, read as files)"

    def iter_objects(self) -> t.Iterator[SourceObject]:
        for bucket in self.buckets:
            bucket_root = os.path.join(self.root, bucket)
            meta_root = os.path.join(self.root, MINIO_META_DIR, "buckets", bucket)
            for rel, st in _walk_files(bucket_root):
                yield SourceObject(
                    source="minio",
                    src_bucket=bucket,
                    rel=rel,
                    size=st.st_size,
                    mtime=st.st_mtime,
                    path=os.path.join(bucket_root, rel),
                    headers=_fs_json_headers(os.path.join(meta_root, rel, "fs.json")),
                )

    def open(self, obj: SourceObject) -> t.BinaryIO:
        return open(obj.path, "rb")

    def stat(self, obj: SourceObject) -> tuple[int, float] | None:
        try:
            st = os.stat(obj.path)
        except OSError:
            return None
        return st.st_size, st.st_mtime


def list_minio_bucket_dirs(root: str) -> list[str]:
    return sorted(
        name
        for name in os.listdir(root)
        if name != MINIO_META_DIR and os.path.isdir(os.path.join(root, name))
    )


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


@dataclass
class Decision:
    obj: SourceObject
    rule: Rule
    bucket: str = ""  # real destination bucket name (copy only)
    key: str = ""
    headers: dict[str, t.Any] = field(default_factory=dict)
    # Use the headers the reader reports when it opens the object (MinIO:
    # fs.json, or the GetObject response with the endpoint reader).
    source_headers: bool = False


def default_headers(name: str) -> dict[str, t.Any]:
    """What django-storages' S3 backend would set for a file of this name."""
    content_type, encoding = mimetypes.guess_type(name)
    headers: dict[str, t.Any] = {
        "ContentType": content_type or "application/octet-stream"
    }
    if encoding:
        headers["ContentEncoding"] = encoding
    return headers


def ora2_headers(content_path: str) -> dict[str, t.Any]:
    meta_path = os.path.join(os.path.dirname(content_path), "metadata.json")
    try:
        with open(meta_path, encoding="utf-8") as f:
            content_type = json.load(f).get("Content-Type")
    except (OSError, ValueError):
        content_type = None
    return {"ContentType": content_type or "application/octet-stream"}


class Planner:
    def __init__(self, rules: list[Rule], buckets: dict[str, str]) -> None:
        self.rules = rules
        self.buckets = buckets
        # real bucket name -> logical name, first logical key wins
        self.logical: dict[str, str] = {}
        for key in BUCKET_KEYS:
            name = buckets.get(key) or ""
            if name and name not in self.logical:
                self.logical[name] = key

    def decide(self, obj: SourceObject) -> Decision:
        src_logical = self.logical.get(obj.src_bucket, "")
        for rule in self.rules:
            if not rule.matches(obj.source, src_logical, obj.rel, obj.src_bucket):
                continue
            decision = Decision(obj=obj, rule=rule)
            if rule.action == "skip":
                return decision
            if rule.bucket == "=":
                decision.bucket = obj.src_bucket
            else:
                decision.bucket = self.buckets.get(rule.bucket) or ""
                if not decision.bucket:
                    raise PreflightError(
                        f"rule for {obj.source}:{obj.rel} targets bucket "
                        f"{rule.bucket}, which is not configured "
                        f"({bucket_config_key(rule.bucket)} is empty)"
                    )
            key = obj.rel
            if rule.kind == "ora2":
                # <bucket dir>/<prefix>/<key>/content -> <prefix>/<key>
                key = key.split("/", 1)[1].rsplit("/", 1)[0]
            if rule.strip and key.startswith(rule.strip):
                key = key[len(rule.strip) :]
            decision.key = rule.prefix + key
            if rule.kind == "gzip":
                # Mirror the plugin's import/export storage wrapper.
                decision.headers = {"ContentType": "application/gzip"}
            elif rule.kind == "ora2":
                decision.headers = ora2_headers(obj.path)
            elif obj.source == "minio":
                decision.headers = dict(obj.headers) or default_headers(obj.rel)
                decision.source_headers = True
            else:
                decision.headers = default_headers(obj.rel)
            return decision
        raise PreflightError(f"no rule matched {obj.source}:{obj.rel}")


# ---------------------------------------------------------------------------
# Destination
# ---------------------------------------------------------------------------


def make_s3_client(
    endpoint: str, region: str, access: str = "", secret: str = ""
) -> t.Any:
    import boto3
    from botocore.config import Config

    kwargs: dict[str, t.Any] = {}
    if access or secret:
        kwargs = {"aws_access_key_id": access, "aws_secret_access_key": secret}
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=region or "us-east-1",
        config=Config(
            signature_version="s3v4",
            # RustFS compatibility, as in the plugin's Django settings.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            retries={"max_attempts": 5, "mode": "standard"},
            max_pool_connections=64,
        ),
        **kwargs,
    )


def list_bucket(client: t.Any, bucket: str) -> dict[str, tuple[int, float]]:
    """key -> (size, LastModified epoch), from listings only (no HEADs)."""
    out = {}
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket):
        for item in page.get("Contents", []):
            out[item["Key"]] = (int(item["Size"]), item["LastModified"].timestamp())
    return out


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


class CappedLines:
    """A list that keeps the first MAX_REPORT_LINES entries but counts all,
    so millions of per-object lines can't exhaust memory."""

    def __init__(self) -> None:
        self.items: list[str] = []
        self.count = 0

    def append(self, text: str) -> None:
        self.count += 1
        if len(self.items) < MAX_REPORT_LINES:
            self.items.append(text)

    def __len__(self) -> int:
        return self.count

    def __bool__(self) -> bool:
        return self.count > 0

    def __iter__(self) -> t.Iterator[str]:
        yield from self.items
        if self.count > len(self.items):
            yield f"... and {self.count - len(self.items)} more like this (not shown)"


@dataclass
class Report:
    copied: Counter[str] = field(default_factory=Counter)
    new: Counter[str] = field(default_factory=Counter)
    changed: Counter[str] = field(default_factory=Counter)
    same: Counter[str] = field(default_factory=Counter)
    dest_newer: Counter[str] = field(default_factory=Counter)
    bytes_to_copy: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)
    catch_all_dirs: Counter[str] = field(default_factory=Counter)
    lines: CappedLines = field(default_factory=CappedLines)
    failures: CappedLines = field(default_factory=CappedLines)
    retries: CappedLines = field(default_factory=CappedLines)

    def line(self, text: str) -> None:
        self.lines.append(text)


def emit(text: str = "") -> None:
    print(text, flush=True)


def build_readers(plan: dict[str, t.Any], planner: Planner) -> list[Reader]:
    if plan["from"] == "filesystem":
        readers: list[Reader] = []
        only = plan.get("only") or []
        for source, root in sorted(plan.get("sources", {}).items()):
            if only and source not in only:
                continue
            if not os.path.isdir(root):
                raise PreflightError(f"source {source!r}: {root} is not a directory")
            readers.append(FilesystemReader(source, root))
        if not readers:
            raise PreflightError(
                "no filesystem source selected. Configured sources: "
                f"{sorted(plan.get('sources', {}))}; --only: {only}"
            )
        return readers
    minio = plan.get("minio") or {}
    if minio.get("endpoint"):
        return [build_endpoint_reader(minio, planner)]
    root = minio.get("root") or ""
    if not root:
        raise PreflightError("no MinIO data dir is mounted in this job")
    if detect_minio_format(root) != "fs":
        raise PreflightError(XL_FORMAT_MESSAGE)
    return [
        MinioFilesReader(
            root, select_minio_buckets(list_minio_bucket_dirs(root), planner)
        )
    ]


_RESPONSE_HEADERS = (
    "ContentType",
    "ContentEncoding",
    "CacheControl",
    "ContentDisposition",
    "ContentLanguage",
)


def whole_seconds(when: t.Any) -> float:
    """A server timestamp truncated to the second.

    MinIO lists LastModified with milliseconds but HEAD returns an HTTP date
    (whole seconds). Comparing them as is makes the copy's "changed while we
    read it" guard fire on every object, forever.
    """
    return float(int(when.timestamp()))


class EndpointReader:
    """A MinIO that is still running, read through the S3 API.

    Works for any MinIO release and data format (including xl), because the
    server does the reading. Listing gives size and LastModified, so the
    diff stays listing-only on both sides.
    """

    def __init__(
        self, client: t.Any, buckets: t.Iterable[str], endpoint: str = ""
    ) -> None:
        self.client = client
        self.buckets = list(buckets)
        self.description = f"minio: server at {endpoint or '?'} (S3 API)"

    def iter_objects(self) -> t.Iterator[SourceObject]:
        for bucket in self.buckets:
            paginator = self.client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=bucket):
                for item in page.get("Contents", []):
                    if item["Key"].endswith("/"):
                        continue  # directory marker, not a file
                    yield SourceObject(
                        source="minio",
                        src_bucket=bucket,
                        rel=item["Key"],
                        size=int(item["Size"]),
                        mtime=whole_seconds(item["LastModified"]),
                    )

    def open(self, obj: SourceObject) -> t.BinaryIO:
        response = self.client.get_object(Bucket=obj.src_bucket, Key=obj.rel)
        headers = {k: response[k] for k in _RESPONSE_HEADERS if response.get(k)}
        if response.get("Metadata"):
            headers["Metadata"] = dict(response["Metadata"])
        obj.headers = headers
        body: t.BinaryIO = response["Body"]
        return body

    def stat(self, obj: SourceObject) -> tuple[int, float] | None:
        try:
            head = self.client.head_object(Bucket=obj.src_bucket, Key=obj.rel)
        except Exception:  # noqa: BLE001
            return None
        return int(head["ContentLength"]), whole_seconds(head["LastModified"])


def build_endpoint_reader(minio: dict[str, t.Any], planner: Planner) -> Reader:
    endpoint = minio["endpoint"]
    secret = os.environ.get(MINIO_SECRET_KEY_ENV, "")
    if not secret:
        raise PreflightError(
            f"{MINIO_SECRET_KEY_ENV} is empty: set OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY"
        )
    client = make_s3_client(
        endpoint, "us-east-1", os.environ.get(MINIO_ACCESS_KEY_ENV, ""), secret
    )
    try:
        names = sorted(b["Name"] for b in client.list_buckets().get("Buckets", []))
    except Exception as exc:  # noqa: BLE001
        raise PreflightError(
            f"can't list buckets on the MinIO at {endpoint}: {exc}. Is it still "
            "running, and is OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY its root secret?"
        ) from exc
    return EndpointReader(client, select_minio_buckets(names, planner), endpoint)


def select_minio_buckets(names: list[str], planner: Planner) -> list[str]:
    """Every source bucket is copied. One that maps to no configured bucket
    goes, as is, into a private rustfs bucket of the same name."""
    for name in names:
        if name not in planner.logical:
            emit(
                f"NOTE: source bucket {name!r} matches no OBJSTORAGE_*_BUCKET_NAME: "
                "it is copied as is into a private rustfs bucket of the same name, "
                "which Open edX doesn't use. If it was renamed, carry the name over "
                "(guide step B); to leave it out, add the EXTRA_RULES entry "
                f'{{source: minio, src_bucket: {name}, match: "**", action: skip}}.'
            )
    return list(names)


def iter_decisions(
    readers: list[Reader], planner: Planner, report: Report | None = None
) -> t.Iterator[tuple[Reader, Decision]]:
    """Walk the source and yield what to copy, one object at a time. With a
    report, also count skips and note flagged/catch-all objects."""
    for reader in readers:
        for obj in reader.iter_objects():
            decision = planner.decide(obj)
            if report is not None:
                where = f"{obj.source}:{obj.src_bucket + '/' if obj.src_bucket else ''}{obj.rel}"  # noqa: E501
                if decision.rule.action == "skip":
                    report.skipped[decision.rule.reason or "skipped"] += 1
                    if decision.rule.warn:
                        report.line(f"SKIP  {where}  ({decision.rule.reason})")
                elif decision.rule.flag == CATCH_ALL_FLAG:
                    top = (
                        obj.rel.split("/", 1)[0]
                        if "/" in obj.rel
                        else "(top-level files)"
                    )
                    prefix = (
                        f"{obj.src_bucket}/" if obj.src_bucket else f"{obj.source}/"
                    )
                    report.catch_all_dirs[prefix + top] += 1
                elif decision.rule.flag:
                    report.line(f"FLAG  {where}  ({decision.rule.flag})")
            if decision.rule.action != "skip":
                yield reader, decision


class DestIndex:
    """Destination listings, kept in a temporary SQLite file.

    The diff needs (size, LastModified) for every destination key. Holding
    millions of them in a dict can exhaust a small container's memory, so
    they go to disk instead and memory stays flat whatever the object count.
    Buckets are listed lazily, the first time a decision targets them.
    """

    def __init__(
        self, dest: t.Any, configured: set[str], dry_run: bool, report: Report
    ) -> None:
        self.dest = dest
        self.configured = configured
        self.dry_run = dry_run
        self.report = report
        self.loaded: set[str] = set()
        self.dir = tempfile.mkdtemp(prefix="objstorage-migrate-")
        self.db = sqlite3.connect(os.path.join(self.dir, "dest.sqlite3"))
        self.db.execute("PRAGMA journal_mode=OFF")
        self.db.execute("PRAGMA synchronous=OFF")
        self.db.execute(
            "CREATE TABLE objects (bucket TEXT NOT NULL, key TEXT NOT NULL, "
            "size INTEGER NOT NULL, mtime REAL NOT NULL, PRIMARY KEY (bucket, key)) "
            "WITHOUT ROWID"
        )

    def close(self) -> None:
        self.db.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def load(self, bucket: str) -> None:
        if bucket in self.loaded:
            return
        self.loaded.add(bucket)
        try:
            paginator = self.dest.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=bucket):
                self.db.executemany(
                    "INSERT OR REPLACE INTO objects VALUES (?, ?, ?, ?)",
                    [
                        (
                            bucket,
                            item["Key"],
                            int(item["Size"]),
                            item["LastModified"].timestamp(),
                        )
                        for item in page.get("Contents", [])
                    ],
                )
            self.db.commit()
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code != "NoSuchBucket":
                raise PreflightError(
                    f"can't list destination bucket {bucket!r}: {exc}"
                ) from exc
            if bucket in self.configured and not self.dry_run:
                raise PreflightError(
                    f"can't list destination bucket {bucket!r}: it doesn't exist. Was "
                    "`tutor local do init --limit=objectstorage` run (the migrate "
                    "command runs it first)?"
                ) from exc
            if self.dry_run:
                # The real run creates it (init step, or below).
                self.report.line(
                    f"NOTE  bucket {bucket!r} doesn't exist yet; it will be created"
                )
                return
            # A MinIO bucket that maps to no configured bucket: a private
            # bucket of the same name (rustfs buckets start without any
            # anonymous policy).
            self.dest.create_bucket(Bucket=bucket)
            self.report.line(
                f"NOTE  created private bucket {bucket!r} (unmapped MinIO bucket)"
            )

    def get(self, bucket: str, key: str) -> tuple[int, float] | None:
        self.load(bucket)
        row = self.db.execute(
            "SELECT size, mtime FROM objects WHERE bucket = ? AND key = ?",
            (bucket, key),
        ).fetchone()
        return (int(row[0]), float(row[1])) if row else None


def bounded_map(
    func: t.Callable[[t.Any], t.Any], items: t.Iterable[t.Any], workers: int
) -> None:
    """Run func over items with `workers` threads, never queueing more than a
    few items per thread (pool.map would materialise the whole iterable)."""
    slots = threading.BoundedSemaphore(workers * 4)

    def task(item: t.Any) -> None:
        try:
            func(item)
        finally:
            slots.release()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for item in items:
            slots.acquire()
            pool.submit(task, item)


def run(plan: dict[str, t.Any], dest: t.Any) -> int:
    rules = build_rules(plan.get("extra_rules") or [])
    planner = Planner(rules, plan["buckets"])
    readers = build_readers(plan, planner)
    for reader in readers:
        emit(f"reading from {reader.description}")
    dry_run = bool(plan.get("dry_run"))
    verbose = bool(plan.get("verbose"))
    workers = max(1, int(plan.get("workers") or 8))
    report = Report()
    lock = threading.Lock()

    if plan.get("verify_only"):
        # Compare only: no listing diff, no copy, no bucket creation. Safe
        # after the switch, when a full run would copy back what Open edX
        # deleted since.
        missing = CappedLines()
        compared: Counter[str] = Counter()
        mismatches = verify(
            dest,
            iter_decisions(readers, planner, report),
            workers,
            missing=missing,
            compared=compared,
        )
        print_verify_only_report(report, compared, missing, mismatches)
        return EXIT_FAILED if mismatches else EXIT_OK

    def copy_one(item: tuple[Reader, Decision]) -> None:
        reader, d = item
        before = (d.obj.size, d.obj.mtime)  # as listed when planning
        try:
            with contextlib.closing(reader.open(d.obj)) as body:
                headers = d.headers
                if d.source_headers and d.obj.headers:
                    headers = d.obj.headers
                extra = dict(headers)
                extra["Metadata"] = {
                    **headers.get("Metadata", {}),
                    MIGRATED_MARKER: "1",
                }
                dest.upload_fileobj(body, d.bucket, d.key, ExtraArgs=extra)
            after = reader.stat(d.obj)
        except Exception as exc:  # noqa: BLE001
            with lock:
                report.failures.append(f"FAIL  {d.bucket}/{d.key}: {exc}")
            return
        if before != after:
            # Changed while we read it: drop our copy so the next pass
            # copies the final version instead of comparing timestamps.
            try:
                dest.delete_object(Bucket=d.bucket, Key=d.key)
            except Exception:  # noqa: BLE001
                pass
            with lock:
                report.retries.append(
                    f"RETRY {d.bucket}/{d.key}  (source changed during copy; "
                    "run the migration again)"
                )
            return
        with lock:
            report.copied[d.bucket] += 1
        if verbose:
            emit(f"COPY  {d.bucket}/{d.key}")

    def to_copy(index: DestIndex) -> t.Iterator[tuple[Reader, Decision]]:
        """Diff each planned object against the destination listing."""
        for reader, d in iter_decisions(readers, planner, report):
            existing = index.get(d.bucket, d.key)
            if existing is None:
                report.new[d.bucket] += 1
            elif d.obj.mtime > existing[1]:
                report.changed[d.bucket] += 1
            else:
                report.same[d.bucket] += 1
                if existing[0] != d.obj.size:
                    report.dest_newer[d.bucket] += 1
                    report.line(
                        f"NEWER {d.bucket}/{d.key}  (destination is newer than "
                        "the source and differs in size; kept)"
                    )
                continue
            report.bytes_to_copy[d.bucket] += d.obj.size
            if not dry_run:
                yield reader, d

    # 1-3. plan, diff and copy in one streaming pass: memory doesn't grow
    # with the number of objects.
    index = DestIndex(dest, set(planner.logical), dry_run, report)
    try:
        bounded_map(copy_one, to_copy(index), workers)
    finally:
        index.close()

    # 4. verify: a second walk of the source. Every planned object is
    # compared, including those kept because the destination was newer: if
    # the destination is our own copy (marker set), a difference means the
    # source was edited after the copy without a newer mtime; an object Open
    # edX rewrote has no marker and is only noted.
    mismatches = CappedLines()
    if plan.get("verify") and not dry_run:
        mismatches = verify(dest, iter_decisions(readers, planner), workers)

    print_report(report, dry_run, mismatches)
    if report.failures or report.retries or mismatches:
        return EXIT_FAILED
    return EXIT_OK


def md5_stream(stream: t.BinaryIO) -> str:
    digest = hashlib.md5()  # noqa: S324 - integrity check, not security
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def is_not_found(exc: Exception) -> bool:
    code = getattr(exc, "response", {}).get("Error", {}).get("Code")
    return code in ("NoSuchKey", "404", "NotFound")


def verify(
    dest: t.Any,
    decisions: t.Iterable[tuple[Reader, Decision]],
    workers: int,
    missing: CappedLines | None = None,
    compared: Counter[str] | None = None,
) -> CappedLines:
    """Compare source and destination by MD5. With `missing`, an object
    absent from the destination is recorded there instead of failing (after
    the switch, Open edX may have deleted it on purpose)."""
    mismatches = CappedLines()
    lock = threading.Lock()

    def check(item: tuple[Reader, Decision]) -> None:
        reader, d = item
        try:
            response = dest.get_object(Bucket=d.bucket, Key=d.key)
        except Exception as exc:  # noqa: BLE001
            with lock:
                if missing is not None and is_not_found(exc):
                    missing.append(
                        f"MISSING {d.bucket}/{d.key}  (not in rustfs: deleted by "
                        "Open edX after the switch, or never copied)"
                    )
                else:
                    mismatches.append(f"VERIFY {d.bucket}/{d.key}: {exc}")
            return
        if compared is not None:
            with lock:
                compared[d.bucket] += 1
        if MIGRATED_MARKER not in (response.get("Metadata") or {}):
            # Rewritten by Open edX after the copy (e.g. a new profile image
            # after cutover): not ours to compare.
            response["Body"].close()
            emit(f"NOTE  {d.bucket}/{d.key}: changed by Open edX after the copy")
            return
        try:
            target = md5_stream(response["Body"])
            with contextlib.closing(reader.open(d.obj)) as body:
                source = md5_stream(body)
        except Exception as exc:  # noqa: BLE001
            with lock:
                mismatches.append(f"VERIFY {d.bucket}/{d.key}: {exc}")
            return
        if source != target:
            with lock:
                mismatches.append(
                    f"VERIFY {d.bucket}/{d.key}: checksum differs from the source "
                    "(the source changed after it was copied with an mtime that "
                    "isn't newer; `touch` it and run the migration again)"
                )

    bounded_map(check, decisions, workers)
    return mismatches


def print_verify_only_report(
    report: Report,
    compared: Counter[str],
    missing: CappedLines,
    mismatches: CappedLines,
) -> None:
    emit("")
    emit("=== objectstorage-migrate report (verify only: nothing copied)")
    for bucket in sorted(compared):
        emit(f"{bucket}: compared={compared[bucket]}")
    if report.skipped:
        emit("skipped (not compared):")
        for reason, count in sorted(report.skipped.items()):
            emit(f"  {count:>8}  {reason}")
    for text in missing:
        emit(text)
    for text in mismatches:
        emit(text)
    if missing:
        emit(
            f"{len(missing)} object(s) not in rustfs. After the switch this is "
            "expected for files Open edX deleted; `do objectstorage-verify` "
            "checks the files the database still refers to. Don't re-run the "
            "copy to fill them in: it would bring deleted files back."
        )
    if mismatches:
        emit(f"{len(mismatches)} object(s) failed verification.")


def print_report(report: Report, dry_run: bool, mismatches: CappedLines) -> None:
    emit("")
    emit(
        "=== objectstorage-migrate report"
        + (" (dry run: nothing copied)" if dry_run else "")
    )
    buckets = sorted(
        set(report.new) | set(report.changed) | set(report.same) | set(report.copied)
    )
    for bucket in buckets:
        emit(
            f"{bucket}: new={report.new[bucket]} changed={report.changed[bucket]} "
            f"same={report.same[bucket]} dest-newer={report.dest_newer[bucket]} "
            f"to-copy-bytes={report.bytes_to_copy[bucket]}"
            + ("" if dry_run else f" copied={report.copied[bucket]}")
        )
    if not buckets:
        emit("(no objects to copy)")
    if report.skipped:
        emit("skipped:")
        for reason, count in sorted(report.skipped.items()):
            emit(f"  {count:>8}  {reason}")
    if report.catch_all_dirs:
        emit(
            "top-level dirs copied to the public bucket by the catch-all rule "
            "(review these):"
        )
        for name, count in sorted(report.catch_all_dirs.items()):
            emit(f"  {count:>8}  {name}")
    for text in report.lines:
        emit(text)
    for text in report.failures:
        emit(text)
    for text in report.retries:
        emit(text)
    for text in mismatches:
        emit(text)
    if report.failures:
        emit(f"{len(report.failures)} object(s) failed to copy.")
    if report.retries:
        emit(
            f"{len(report.retries)} object(s) changed while being copied and "
            "were not copied: run the migration again."
        )
    if mismatches:
        emit(f"{len(mismatches)} object(s) failed verification.")


def load_plan() -> dict[str, t.Any]:
    raw = os.environ.get(PLAN_ENV, "")
    if not raw:
        raise PreflightError(f"{PLAN_ENV} is not set")
    plan: dict[str, t.Any] = json.loads(raw)
    return plan


def main() -> int:
    try:
        plan = load_plan()
        dest = make_s3_client(plan["dest"]["endpoint"], plan["dest"].get("region", ""))
        return run(plan, dest)
    except PreflightError as exc:
        emit(f"ERROR: {exc}")
        return EXIT_PREFLIGHT


if __name__ == "__main__":
    sys.exit(main())
