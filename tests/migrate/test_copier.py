"""Unit tests for the in-job copier: rules, readers, diff, copy, verify.

The copier is plain Python + boto3, so these run without Docker: S3 is
moto's in-memory implementation and the sources are temporary directories.
"""

from __future__ import annotations

import datetime
import io
import json
import os
import threading
import time
import typing as t

import boto3
import pytest
from moto import mock_aws

from tutorobjectstorage.migrate import copier

BUCKETS = {
    "BUCKET": "openedx",
    "FILE_UPLOAD": "openedxuploads",
    "VIDEO_UPLOAD": "openedxvideos",
    "GRADES": "openedxgrades",
    "OPENEDX_LEARNING": "openedxlearning",
    "IMPORT_EXPORT": "openedximportexport",
    "DISCOVERY": "discoveryuploads",
    "LIVEDEPS": "",
}
OLD = time.time() - 3600  # source files predate every upload in a test


def write(root: str, rel: str, data: bytes = b"x", mtime: float = OLD) -> str:
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    os.utime(path, (mtime, mtime))
    return path


def planner(extra: t.Sequence[t.Any] = ()) -> copier.Planner:
    return copier.Planner(copier.build_rules(extra), BUCKETS)


def decide(
    source: str, rel: str, src_bucket: str = "", path: str = ""
) -> copier.Decision:
    obj = copier.SourceObject(
        source=source, rel=rel, size=1, mtime=OLD, src_bucket=src_bucket, path=path
    )
    return planner().decide(obj)


# --- globs ------------------------------------------------------------------


@pytest.mark.parametrize(
    "pattern,path,expected",
    [
        ("*.csv", "cohorts.csv", True),
        ("*.csv", "reports/cohorts.csv", False),
        ("grades/**", "grades/a/b.csv", True),
        ("grades/**", "grades", False),
        ("block-v1:*/**", "block-v1:edX+D+1+type@course+block@course/123", True),
        ("*/*/edx_sga/**", "org/course/edx_sga/blk/abc.pdf", True),
        ("*/*/edx_sga/**", "edx_sga/blk/abc.pdf", False),
        ("**", "anything/at/all", True),
        ("a?c", "abc", True),
        ("a?c", "a/c", False),
    ],
)
def test_glob_semantics(pattern: str, path: str, expected: bool) -> None:
    assert bool(copier.glob_to_regex(pattern).match(path)) is expected


# --- rule table: filesystem ---------------------------------------------------

FS_CASES = [
    # (source, rel, expected bucket or None for skip, expected key)
    ("media", "block-v1:edX+DemoX+Demo+type@course+block@course/1700000000", None, ""),
    ("media", "i4x:edX+Demo/123", None, ""),
    ("media", "olx_import/abc/course.tar.gz", None, ""),
    ("media", "library_restore/x.zip", None, ""),
    ("media", "livedeps/archive.zip", None, ""),
    ("media", "bulk_user_retirement_files/users.csv", None, ""),
    ("media", "edX_DemoX_Demo_cohorts_2026-01-01.csv", None, ""),
    ("media", "staged-content-temp/1/2/asset.png", None, ""),
    ("media", "user_tasks/2026/01/02/course.tar.gz", "openedximportexport",
     "user_tasks/2026/01/02/course.tar.gz"),
    ("media", "course_metadata_export/course-v1:a+b+c.json", "openedximportexport",
     "course_metadata_export/course-v1:a+b+c.json"),
    ("media", "grades/abc/report.csv", "openedxgrades",
     "openedx/media/grades/abc/report.csv"),
    ("media", "profile-images/abc_50.jpg", "openedx",
     "openedx/media/profile-images/abc_50.jpg"),
    ("media", "video-images/thumb.png", "openedx",
     "openedx/media/video-images/thumb.png"),
    ("media", "video-transcripts/t.sjson", "openedx",
     "openedx/media/video-transcripts/t.sjson"),
    ("media", "scorm/abc/index.html", "openedx", "scorm/abc/index.html"),
    ("media", "reports/nested.csv", "openedx", "reports/nested.csv"),
    ("media", "org/course/edx_sga/blk/sub.pdf", "openedx",
     "org/course/edx_sga/blk/sub.pdf"),
    ("media-private", "openedx-learning/media/a.png", "openedxlearning", "media/a.png"),
    ("media-private", "other/secret.txt", None, ""),
    ("ora2", "openedxuploads/submissions_attachments/k1/k2/metadata.json", None, ""),
    ("ora2", "stray.txt", None, ""),
    ("discovery", "media/course/image/x.jpg", "discoveryuploads",
     "media/course/image/x.jpg"),
    ("discovery", "organization/logos/y.png", "discoveryuploads",
     "organization/logos/y.png"),
]  # fmt: skip


@pytest.mark.parametrize("source,rel,bucket,key", FS_CASES)
def test_filesystem_rules(source: str, rel: str, bucket: str | None, key: str) -> None:
    decision = decide(source, rel)
    if bucket is None:
        assert decision.rule.action == "skip", decision
    else:
        assert decision.rule.action == "copy"
        assert (decision.bucket, decision.key) == (bucket, key)


def test_ora2_collapses_content_and_reads_content_type(tmp_path: t.Any) -> None:
    root = str(tmp_path)
    content = write(root, "openedxuploads/submissions_attachments/s1/c/i/0/content")
    write(
        root,
        "openedxuploads/submissions_attachments/s1/c/i/0/metadata.json",
        json.dumps({"Content-Type": "application/pdf"}).encode(),
    )
    decision = decide(
        "ora2", "openedxuploads/submissions_attachments/s1/c/i/0/content", path=content
    )
    assert decision.bucket == "openedxuploads"
    assert decision.key == "submissions_attachments/s1/c/i/0"
    assert decision.headers == {"ContentType": "application/pdf"}


def test_import_export_gets_the_wrappers_headers() -> None:
    decision = decide("media", "user_tasks/2026/01/02/course.tar.gz")
    # application/gzip and no ContentEncoding, like the plugin's wrapper.
    assert decision.headers == {"ContentType": "application/gzip"}


def test_default_headers_follow_django_storages() -> None:
    assert decide("media", "a/b.png").headers == {"ContentType": "image/png"}
    assert decide("media", "a/b.tar.gz").headers == {
        "ContentType": "application/x-tar",
        "ContentEncoding": "gzip",
    }
    assert decide("media", "a/noext").headers == {
        "ContentType": "application/octet-stream"
    }


def test_catch_all_never_receives_private_paths() -> None:
    for rel in (
        "livedeps/archive.zip",
        "bulk_user_retirement_files/a.csv",
        "x_cohorts.csv",
        "user_tasks/2026/01/01/c.tar.gz",
    ):
        decision = decide("media", rel)
        assert decision.bucket != "openedx", rel


# --- rule table: MinIO -------------------------------------------------------

MINIO_CASES = [
    ("openedx", "block-v1:x/1", None, ""),
    ("openedx", "livedeps/archive.zip", None, ""),
    ("openedx", "a_cohorts.csv", None, ""),
    ("openedx", "user_tasks/2026/01/01/c.tar.gz", "openedximportexport",
     "user_tasks/2026/01/01/c.tar.gz"),
    ("openedx", "openedx/media/profile-images/a.jpg", "openedx",
     "openedx/media/profile-images/a.jpg"),
    ("openedxgrades", "openedx/media/grades/r.csv", "openedxgrades",
     "openedx/media/grades/r.csv"),
    # *.csv skips only apply to the default-storage bucket
    ("openedxgrades", "top.csv", "openedxgrades", "top.csv"),
    ("openedxuploads", "submissions_attachments/k", "openedxuploads",
     "submissions_attachments/k"),
    ("discoveryuploads", "media/course/image/x.jpg", "discoveryuploads",
     "media/course/image/x.jpg"),
]  # fmt: skip


@pytest.mark.parametrize("src_bucket,rel,bucket,key", MINIO_CASES)
def test_minio_rules(src_bucket: str, rel: str, bucket: str | None, key: str) -> None:
    decision = decide("minio", rel, src_bucket=src_bucket)
    if bucket is None:
        assert decision.rule.action == "skip"
    else:
        assert (decision.bucket, decision.key) == (bucket, key)


def test_extra_rules_take_precedence() -> None:
    extra = [{"source": "media", "match": "scorm/**", "action": "skip", "reason": "x"}]
    obj = copier.SourceObject(source="media", rel="scorm/a.html", size=1, mtime=OLD)
    assert planner(extra).decide(obj).rule.action == "skip"


@pytest.mark.parametrize(
    "bad",
    [
        {"source": "media", "match": "a/**", "action": "copy", "bucket": "NOPE"},
        {"source": "nope", "match": "a/**", "action": "skip"},
        {"source": "media", "match": "", "action": "skip"},
        {"source": "media", "match": "a", "action": "move"},
        {"source": "media", "match": "a", "action": "skip", "typo": 1},
        "not a mapping",
    ],
)
def test_invalid_extra_rules_are_rejected(bad: t.Any) -> None:
    with pytest.raises(copier.PreflightError):
        copier.build_rules([bad])


def test_rule_to_an_unconfigured_bucket_is_an_error() -> None:
    buckets = dict(BUCKETS, DISCOVERY="")
    p = copier.Planner(copier.build_rules(), buckets)
    obj = copier.SourceObject(source="discovery", rel="a.png", size=1, mtime=OLD)
    with pytest.raises(copier.PreflightError, match="DISCOVERY"):
        p.decide(obj)


# --- MinIO data dir ---------------------------------------------------------


def make_minio_fs(root: str) -> None:
    write(root, ".minio.sys/format.json", b'{"version":"1","format":"fs"}')
    write(root, "openedx/openedx/media/profile-images/a.jpg", b"jpg")
    write(
        root,
        ".minio.sys/buckets/openedx/openedx/media/profile-images/a.jpg/fs.json",
        json.dumps(
            {
                "meta": {
                    "content-type": "image/jpeg",
                    "etag": "abc",
                    "X-Amz-Meta-Owner": "me",
                }
            }
        ).encode(),
    )


def test_detect_minio_format(tmp_path: t.Any) -> None:
    root = str(tmp_path)
    make_minio_fs(root)
    assert copier.detect_minio_format(root) == "fs"
    write(root, ".minio.sys/format.json", b'{"format":"xl-single"}')
    assert copier.detect_minio_format(root) == "xl"


def test_detect_minio_format_without_readable_format_json(tmp_path: t.Any) -> None:
    root = str(tmp_path)
    make_minio_fs(root)
    fmt_path = os.path.join(root, ".minio.sys/format.json")
    os.chmod(fmt_path, 0)  # root-owned 600 on Linux volumes
    try:
        if os.access(fmt_path, os.R_OK):
            pytest.skip("running as root: can't simulate an unreadable file")
        assert copier.detect_minio_format(root) == "fs"
        write(root, "openedx/some/key/xl.meta")
        assert copier.detect_minio_format(root) == "xl"
    finally:
        os.chmod(fmt_path, 0o600)


def test_not_a_minio_dir(tmp_path: t.Any) -> None:
    with pytest.raises(copier.PreflightError, match="not a MinIO data dir"):
        copier.detect_minio_format(str(tmp_path))


def test_fs_json_headers(tmp_path: t.Any) -> None:
    root = str(tmp_path)
    make_minio_fs(root)
    reader = copier.MinioFilesReader(root, ["openedx"])
    (obj,) = list(reader.iter_objects())
    assert obj.rel == "openedx/media/profile-images/a.jpg"
    assert obj.headers == {"ContentType": "image/jpeg", "Metadata": {"owner": "me"}}


# --- end to end against moto ---------------------------------------------------


@pytest.fixture
def s3() -> t.Iterator[t.Any]:
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        for name in BUCKETS.values():
            if name:
                client.create_bucket(Bucket=name)
        yield client


def fs_plan(tmp_path: t.Any, **extra: t.Any) -> dict[str, t.Any]:
    plan: dict[str, t.Any] = {
        "from": "filesystem",
        "buckets": BUCKETS,
        "sources": {
            "media": str(tmp_path / "media"),
            "ora2": str(tmp_path / "ora2"),
        },
        "workers": 4,
    }
    plan.update(extra)
    return plan


def seed_media(tmp_path: t.Any) -> None:
    media = str(tmp_path / "media")
    write(media, "profile-images/a_50.jpg", b"img")
    write(media, "scorm/pkg/index.html", b"<html>")
    write(media, "user_tasks/2026/01/02/c.tar.gz", b"tgz")
    write(media, "livedeps/archive.zip", b"secret")
    write(media, "x_cohorts.csv", b"pii")
    write(media, "name with spaces & ünïcode.pdf", b"pdf")
    write(media, "big.bin", os.urandom(9 * 1024 * 1024))  # multipart
    ora2 = str(tmp_path / "ora2")
    write(ora2, "openedxuploads/submissions_attachments/s/c/i/0/content", b"essay")
    write(
        ora2,
        "openedxuploads/submissions_attachments/s/c/i/0/metadata.json",
        b'{"Content-Type": "text/plain"}',
    )


def keys(s3: t.Any, bucket: str) -> set[str]:
    return set(copier.list_bucket(s3, bucket))


def test_end_to_end_copy_and_idempotency(
    tmp_path: t.Any, s3: t.Any, capsys: t.Any
) -> None:
    seed_media(tmp_path)
    plan = fs_plan(tmp_path)
    assert copier.run(dict(plan, dry_run=True), s3) == copier.EXIT_OK
    assert keys(s3, "openedx") == set()  # dry run copies nothing

    assert copier.run(plan, s3) == copier.EXIT_OK
    assert keys(s3, "openedx") == {
        "openedx/media/profile-images/a_50.jpg",
        "scorm/pkg/index.html",
        "name with spaces & ünïcode.pdf",
        "big.bin",
    }
    assert keys(s3, "openedximportexport") == {"user_tasks/2026/01/02/c.tar.gz"}
    assert keys(s3, "openedxuploads") == {"submissions_attachments/s/c/i/0"}
    head = s3.head_object(
        Bucket="openedxuploads", Key="submissions_attachments/s/c/i/0"
    )
    assert head["ContentType"] == "text/plain"
    out = capsys.readouterr().out
    assert "livedeps/archive.zip" in out and "x_cohorts.csv" in out

    # Second pass: nothing to copy, and the diff makes no per-object HEADs.
    heads: list[t.Any] = []
    s3.meta.events.register("before-call.s3.HeadObject", lambda **kw: heads.append(kw))
    capsys.readouterr()
    assert copier.run(plan, s3) == copier.EXIT_OK
    assert heads == []
    assert "copied=1" not in capsys.readouterr().out

    # Touch one file: exactly that one is copied again.
    future = time.time() + 3600
    os.utime(tmp_path / "media/scorm/pkg/index.html", (future, future))
    copier.run(plan, s3)
    report = capsys.readouterr().out
    assert "openedx: new=0 changed=1" in report
    assert "copied=1" in report

    # Full checksum verification passes.
    assert copier.run(dict(plan, verify=True), s3) == copier.EXIT_OK


def test_newer_destination_is_kept(tmp_path: t.Any, s3: t.Any, capsys: t.Any) -> None:
    write(str(tmp_path / "media"), "profile-images/a_50.jpg", b"old")
    s3.put_object(
        Bucket="openedx", Key="openedx/media/profile-images/a_50.jpg", Body=b"newer!"
    )
    plan = fs_plan(tmp_path, sources={"media": str(tmp_path / "media")})
    assert copier.run(plan, s3) == copier.EXIT_OK
    body = s3.get_object(Bucket="openedx", Key="openedx/media/profile-images/a_50.jpg")
    assert body["Body"].read() == b"newer!"
    assert (
        "NEWER openedx/openedx/media/profile-images/a_50.jpg" in capsys.readouterr().out
    )
    # --verify does not flag the kept, newer object.
    assert copier.run(dict(plan, verify=True), s3) == copier.EXIT_OK


def test_verify_detects_a_corrupted_copy(tmp_path: t.Any, s3: t.Any) -> None:
    write(str(tmp_path / "media"), "a.txt", b"good")
    plan = fs_plan(tmp_path, sources={"media": str(tmp_path / "media")})
    copier.run(plan, s3)
    head = s3.head_object(Bucket="openedx", Key="a.txt")
    assert head["Metadata"][copier.MIGRATED_MARKER] == "1"
    # Same size, newer, still carrying our marker: a corrupted copy.
    s3.put_object(
        Bucket="openedx", Key="a.txt", Body=b"evil",
        Metadata={copier.MIGRATED_MARKER: "1"},
    )  # fmt: skip
    assert copier.run(dict(plan, verify=True), s3) == copier.EXIT_FAILED


@pytest.mark.parametrize("edited", [b"good, edited", b"evil"])  # size changed / same
def test_verify_catches_a_source_edited_after_the_copy_with_old_mtime(
    tmp_path: t.Any, s3: t.Any, capsys: t.Any, edited: bytes
) -> None:
    media = str(tmp_path / "media")
    write(media, "a.txt", b"good")
    plan = fs_plan(tmp_path, sources={"media": media})
    copier.run(plan, s3)
    write(media, "a.txt", edited)  # mtime kept at OLD, before the upload
    assert copier.run(plan, s3) == copier.EXIT_OK  # listing-only: not recopied
    capsys.readouterr()
    assert copier.run(dict(plan, verify=True), s3) == copier.EXIT_FAILED
    assert "VERIFY openedx/a.txt: checksum differs" in capsys.readouterr().out


def test_verify_ignores_objects_rewritten_by_open_edx(
    tmp_path: t.Any, s3: t.Any, capsys: t.Any
) -> None:
    write(str(tmp_path / "media"), "a.txt", b"good")
    plan = fs_plan(tmp_path, sources={"media": str(tmp_path / "media")})
    copier.run(plan, s3)
    s3.put_object(Bucket="openedx", Key="a.txt", Body=b"new!")  # app write, no marker
    assert copier.run(dict(plan, verify=True), s3) == copier.EXIT_OK
    assert "changed by Open edX after the copy" in capsys.readouterr().out


def test_only_selects_sources(tmp_path: t.Any, s3: t.Any) -> None:
    seed_media(tmp_path)
    copier.run(fs_plan(tmp_path, only=["ora2"]), s3)
    assert keys(s3, "openedx") == set()
    assert keys(s3, "openedxuploads") == {"submissions_attachments/s/c/i/0"}


def test_missing_source_dir_is_a_preflight_error(tmp_path: t.Any, s3: t.Any) -> None:
    plan = fs_plan(tmp_path, sources={"media": str(tmp_path / "nope")})
    with pytest.raises(copier.PreflightError, match="not a directory"):
        copier.run(plan, s3)


def test_minio_end_to_end_with_unmapped_bucket(
    tmp_path: t.Any, s3: t.Any, capsys: t.Any
) -> None:
    root = str(tmp_path / "minio")
    make_minio_fs(root)
    write(root, "openedx/user_tasks/2026/01/01/c.tar.gz", b"tgz")
    write(root, "leftover/thing.txt", b"?")
    plan = {"from": "minio", "buckets": BUCKETS, "minio": {"root": root}}
    assert copier.run(plan, s3) == copier.EXIT_OK
    assert keys(s3, "openedx") == {"openedx/media/profile-images/a.jpg"}
    assert keys(s3, "openedximportexport") == {"user_tasks/2026/01/01/c.tar.gz"}
    head = s3.head_object(Bucket="openedx", Key="openedx/media/profile-images/a.jpg")
    assert head["ContentType"] == "image/jpeg"
    assert head["Metadata"] == {"owner": "me", copier.MIGRATED_MARKER: "1"}
    assert "source bucket 'leftover'" in capsys.readouterr().out


def test_minio_xl_data_stops_with_instructions(tmp_path: t.Any, s3: t.Any) -> None:
    root = str(tmp_path / "minio")
    write(root, ".minio.sys/format.json", b'{"format":"xl-single"}')
    plan = {"from": "minio", "buckets": BUCKETS, "minio": {"root": root}}
    with pytest.raises(copier.PreflightError, match="MINIO_ENDPOINT"):
        copier.run(plan, s3)


def test_main_reports_preflight_errors(
    monkeypatch: t.Any, capsys: t.Any, tmp_path: t.Any
) -> None:
    monkeypatch.delenv(copier.PLAN_ENV, raising=False)
    assert copier.main() == copier.EXIT_PREFLIGHT
    assert "ERROR:" in capsys.readouterr().out


def test_copier_is_self_contained() -> None:
    """The job runs this file alone through `python -`: no package imports."""
    source = open(copier.__file__, encoding="utf-8").read()
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith(("import ", "from ")):
            module = stripped.split()[1]
            assert module.split(".")[0] in {
                "__future__",
                "contextlib",
                "hashlib",
                "json",
                "mimetypes",
                "os",
                "re",
                "shutil",
                "sqlite3",
                "sys",
                "tempfile",
                "threading",
                "typing",
                "collections",
                "concurrent",
                "dataclasses",
                "boto3",
                "botocore",
            }, line
    assert "{% endraw %}" not in source


def test_dry_run_treats_a_missing_bucket_as_empty(
    tmp_path: t.Any, s3: t.Any, capsys: t.Any
) -> None:
    write(str(tmp_path / "media"), "user_tasks/2026/01/01/c.tar.gz")
    s3.delete_bucket(Bucket="openedximportexport")
    plan = fs_plan(tmp_path, sources={"media": str(tmp_path / "media")})
    assert copier.run(dict(plan, dry_run=True), s3) == copier.EXIT_OK
    out = capsys.readouterr().out
    assert "doesn't exist yet" in out and "openedximportexport: new=1" in out
    with pytest.raises(copier.PreflightError, match="can't list"):
        copier.run(plan, s3)


# --- endpoint reader (a running MinIO, through the S3 API) --------------------


class FakeMinio:
    """Just enough of an S3 client to stand in for a running MinIO."""

    def __init__(self, objects: dict[tuple[str, str], tuple[bytes, dict[str, t.Any]]]):
        self.objects = objects
        # Like a real MinIO: the listing has milliseconds, HEAD whole seconds.
        self.mtime = datetime.datetime.fromtimestamp(
            OLD + 0.15, tz=datetime.timezone.utc
        )

    def list_buckets(self) -> dict[str, t.Any]:
        return {"Buckets": [{"Name": b} for b in sorted({b for b, _ in self.objects})]}

    def get_paginator(self, name: str) -> t.Any:
        assert name == "list_objects_v2"
        fake = self

        class Paginator:
            def paginate(self, Bucket: str) -> t.Iterator[dict[str, t.Any]]:  # noqa: N803
                yield {
                    "Contents": [
                        {"Key": k, "Size": len(v[0]), "LastModified": fake.mtime}
                        for (b, k), v in sorted(fake.objects.items())
                        if b == Bucket
                    ]
                }

        return Paginator()

    def get_object(self, Bucket: str, Key: str) -> dict[str, t.Any]:  # noqa: N803
        data, headers = self.objects[(Bucket, Key)]
        return dict(headers, Body=io.BytesIO(data))

    def head_object(self, Bucket: str, Key: str) -> dict[str, t.Any]:  # noqa: N803
        data, _ = self.objects[(Bucket, Key)]
        return {
            "ContentLength": len(data),
            "LastModified": self.mtime.replace(microsecond=0),
        }


def test_endpoint_reader_end_to_end(
    s3: t.Any, monkeypatch: t.Any, capsys: t.Any
) -> None:
    source = FakeMinio(
        {
            ("openedx", "openedx/media/profile-images/a.jpg"): (
                b"jpg",
                {"ContentType": "image/jpeg", "Metadata": {"owner": "me"}},
            ),
            ("openedx", "user_tasks/2026/01/01/c.tar.gz"): (b"tgz", {}),
            ("openedx", "livedeps/archive.zip"): (b"secret", {}),
            ("openedx", "folder/"): (b"", {}),
            ("leftover", "x"): (b"?", {}),
        }
    )
    monkeypatch.setenv(copier.MINIO_SECRET_KEY_ENV, "root-secret")
    monkeypatch.setattr(copier, "make_s3_client", lambda *a, **kw: source)
    plan = {
        "from": "minio",
        "buckets": BUCKETS,
        "minio": {"root": "", "endpoint": "http://minio:9000"},
    }
    assert copier.run(plan, s3) == copier.EXIT_OK
    out = capsys.readouterr().out
    assert "reading from minio: server at http://minio:9000 (S3 API)" in out
    assert "RETRY" not in out  # list/HEAD timestamp precision differs
    assert keys(s3, "openedx") == {"openedx/media/profile-images/a.jpg"}
    assert keys(s3, "openedximportexport") == {"user_tasks/2026/01/01/c.tar.gz"}
    head = s3.head_object(Bucket="openedx", Key="openedx/media/profile-images/a.jpg")
    assert head["ContentType"] == "image/jpeg"
    assert head["Metadata"] == {"owner": "me", copier.MIGRATED_MARKER: "1"}
    tgz = s3.head_object(
        Bucket="openedximportexport", Key="user_tasks/2026/01/01/c.tar.gz"
    )
    assert tgz["ContentType"] == "application/gzip"
    assert "source bucket 'leftover'" in out
    # A second pass (e.g. the file reader after the pod is gone) copies nothing.
    capsys.readouterr()
    assert copier.run(plan, s3) == copier.EXIT_OK
    assert "copied=0" in capsys.readouterr().out
    assert copier.run(dict(plan, verify=True), s3) == copier.EXIT_OK


def test_endpoint_reader_needs_a_secret(s3: t.Any, monkeypatch: t.Any) -> None:
    monkeypatch.delenv(copier.MINIO_SECRET_KEY_ENV, raising=False)
    plan = {"from": "minio", "buckets": BUCKETS, "minio": {"endpoint": "http://m:9000"}}
    with pytest.raises(copier.PreflightError, match="SECRET_KEY"):
        copier.run(plan, s3)


def test_source_changed_during_copy_is_retried_and_fails_the_run(
    tmp_path: t.Any, s3: t.Any, monkeypatch: t.Any, capsys: t.Any
) -> None:
    write(str(tmp_path / "media"), "scorm/pkg/index.html", b"<html>")
    monkeypatch.setattr(copier.FilesystemReader, "stat", lambda self, obj: (1, 1.0))
    plan = fs_plan(tmp_path, sources={"media": str(tmp_path / "media")})
    assert copier.run(plan, s3) == copier.EXIT_FAILED
    out = capsys.readouterr().out
    assert "RETRY openedx/scorm/pkg/index.html" in out
    assert "1 object(s) changed while being copied" in out
    assert "reading from media: files in" in out
    assert keys(s3, "openedx") == set()  # the partial copy was dropped


# --- unmapped MinIO buckets, memory bounds -----------------------------------


def test_unmapped_minio_bucket_is_copied_into_a_private_bucket(
    tmp_path: t.Any, s3: t.Any, capsys: t.Any
) -> None:
    root = str(tmp_path / "minio")
    make_minio_fs(root)
    write(root, "leftover/sub/thing.txt", b"?")
    plan = {"from": "minio", "buckets": BUCKETS, "minio": {"root": root}}
    assert copier.run(dict(plan, dry_run=True), s3) == copier.EXIT_OK
    out = capsys.readouterr().out
    assert "source bucket 'leftover' matches no OBJSTORAGE_*_BUCKET_NAME" in out
    assert "bucket 'leftover' doesn't exist yet; it will be created" in out
    assert "leftover: new=1" in out
    assert copier.run(plan, s3) == copier.EXIT_OK
    assert "created private bucket 'leftover'" in capsys.readouterr().out
    assert keys(s3, "leftover") == {"sub/thing.txt"}
    assert copier.run(dict(plan, verify=True), s3) == copier.EXIT_OK


def test_unmapped_minio_bucket_can_be_skipped_by_its_real_name(
    tmp_path: t.Any, s3: t.Any
) -> None:
    root = str(tmp_path / "minio")
    make_minio_fs(root)
    write(root, "leftover/thing.txt", b"?")
    rule = {
        "source": "minio",
        "src_bucket": "leftover",
        "match": "**",
        "action": "skip",
    }
    plan = {
        "from": "minio",
        "buckets": BUCKETS,
        "minio": {"root": root},
        "extra_rules": [rule],
    }
    assert copier.run(plan, s3) == copier.EXIT_OK
    assert "leftover" not in {b["Name"] for b in s3.list_buckets()["Buckets"]}


def test_bounded_map_never_queues_the_whole_iterable() -> None:
    produced = 0
    in_flight = 0
    peak = 0
    lock = threading.Lock()

    def items() -> t.Iterator[int]:
        nonlocal produced
        for i in range(2000):
            produced += 1
            yield i

    def work(_item: int) -> None:
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, produced - done[0])
        time.sleep(0.0005)
        with lock:
            in_flight -= 1
            done[0] += 1

    done = [0]
    copier.bounded_map(work, items(), workers=4)
    assert done[0] == 2000
    assert peak <= 4 * 4 + 1  # at most workers*4 produced but not finished


def test_report_lines_are_capped_but_counted() -> None:
    lines = copier.CappedLines()
    for i in range(copier.MAX_REPORT_LINES + 7):
        lines.append(f"x{i}")
    assert len(lines) == copier.MAX_REPORT_LINES + 7
    shown = list(lines)
    assert len(shown) == copier.MAX_REPORT_LINES + 1
    assert shown[-1] == "... and 7 more like this (not shown)"


def test_destination_listing_is_not_held_in_memory(tmp_path: t.Any, s3: t.Any) -> None:
    """The diff reads the destination listing from a temporary SQLite file,
    removed when the run ends."""
    write(str(tmp_path / "media"), "scorm/a.html", b"a")
    plan = fs_plan(tmp_path, sources={"media": str(tmp_path / "media")})
    created: list[str] = []
    real = copier.tempfile.mkdtemp

    def spy(**kw: t.Any) -> str:
        path = real(**kw)
        created.append(path)
        return path

    import unittest.mock

    with unittest.mock.patch.object(copier.tempfile, "mkdtemp", spy):
        assert copier.run(plan, s3) == copier.EXIT_OK
    assert created and not os.path.exists(created[0])


def test_verify_only_never_copies_and_reports_deleted_objects(
    tmp_path: t.Any, s3: t.Any, capsys: t.Any
) -> None:
    """After the switch: an object Open edX deleted is reported as missing,
    not copied back; a corrupted copy still fails."""
    media = str(tmp_path / "media")
    write(media, "profile-images/a_50.jpg", b"old photo")
    write(media, "scorm/pkg/index.html", b"<html>")
    plan = fs_plan(tmp_path, sources={"media": media})
    assert copier.run(plan, s3) == copier.EXIT_OK
    s3.delete_object(Bucket="openedx", Key="openedx/media/profile-images/a_50.jpg")
    capsys.readouterr()

    assert copier.run(dict(plan, verify_only=True), s3) == copier.EXIT_OK
    out = capsys.readouterr().out
    assert "verify only: nothing copied" in out
    assert "MISSING openedx/openedx/media/profile-images/a_50.jpg" in out
    assert "openedx: compared=1" in out
    assert keys(s3, "openedx") == {"scorm/pkg/index.html"}  # not resurrected

    s3.put_object(
        Bucket="openedx", Key="scorm/pkg/index.html", Body=b"<evil>",
        Metadata={copier.MIGRATED_MARKER: "1"},
    )  # fmt: skip
    assert copier.run(dict(plan, verify_only=True), s3) == copier.EXIT_FAILED
    assert "VERIFY openedx/scorm/pkg/index.html: checksum differs" in (
        capsys.readouterr().out
    )
