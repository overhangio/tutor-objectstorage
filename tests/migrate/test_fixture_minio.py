"""The copier against a REAL tutor-minio data dir, and optionally real RustFS.

tests/fixtures/minio-fs-2022-03-24.tar.gz was written once by the
Rancher-mirrored `minio:RELEASE.2022-03-24T00-43-44Z` image (the same FS
mode as every tutor-minio release) through `mc cp`, with content types and
user metadata set (.minio.sys/config, the encrypted IAM store, is left
out). CI never pulls a MinIO image: the fixture is the format sample.

The destination is moto by default. Set OBJSTORAGE_MIGRATE_TEST_ENDPOINT
(and _SECRET_KEY) to run the same checks against a live RustFS, as the
`migration-rustfs` CI job does.
"""

from __future__ import annotations

import os
import tarfile
import typing as t

import boto3
import pytest
from moto import mock_aws

from tutorobjectstorage.migrate import copier

FIXTURE = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "fixtures", "minio-fs-2022-03-24.tar.gz"
)
LIVE_ENDPOINT = os.environ.get("OBJSTORAGE_MIGRATE_TEST_ENDPOINT", "")
BUCKETS = {
    "BUCKET": "openedx",
    "FILE_UPLOAD": "openedxuploads",
    "VIDEO_UPLOAD": "openedxvideos",
    "GRADES": "openedxgrades",
    "OPENEDX_LEARNING": "openedxlearning",
    "IMPORT_EXPORT": "openedximportexport",
    "DISCOVERY": "",
    "LIVEDEPS": "",
}


@pytest.fixture
def minio_dir(tmp_path: t.Any) -> str:
    root = str(tmp_path / "minio")
    with tarfile.open(FIXTURE) as tar:
        try:
            tar.extractall(root, filter="data")
        except TypeError:  # Python without extraction filters
            tar.extractall(root)  # noqa: S202 - our own committed fixture
    return root


@pytest.fixture(params=["moto"] + (["rustfs"] if LIVE_ENDPOINT else []))
def dest(request: t.Any) -> t.Iterator[t.Any]:
    if request.param == "moto":
        with mock_aws():
            client = boto3.client("s3", region_name="us-east-1")
            yield client
        return
    client = copier.make_s3_client(
        LIVE_ENDPOINT,
        "us-east-1",
        os.environ.get("OBJSTORAGE_MIGRATE_TEST_ACCESS_KEY", "openedx"),
        os.environ["OBJSTORAGE_MIGRATE_TEST_SECRET_KEY"],
    )
    # Fresh buckets per run: delete what a previous test left behind.
    for name in [n for n in BUCKETS.values() if n]:
        try:
            for item in client.list_objects_v2(Bucket=name).get("Contents", []):
                client.delete_object(Bucket=name, Key=item["Key"])
        except client.exceptions.NoSuchBucket:
            pass
    yield client


def create_buckets(client: t.Any) -> None:
    for name in BUCKETS.values():
        if not name:
            continue
        try:
            client.create_bucket(Bucket=name)
        except Exception as exc:  # noqa: BLE001 - already exists on live RustFS
            if "BucketAlready" not in type(exc).__name__ + str(exc):
                raise


def listing(client: t.Any, bucket: str) -> set[str]:
    return set(copier.list_bucket(client, bucket))


def test_real_minio_fs_data_is_migrated(
    minio_dir: str, dest: t.Any, capsys: t.Any
) -> None:
    assert copier.detect_minio_format(minio_dir) == "fs"
    create_buckets(dest)
    plan = {"from": "minio", "buckets": BUCKETS, "minio": {"root": minio_dir}}

    assert copier.run(plan, dest) == copier.EXIT_OK
    out = capsys.readouterr().out
    assert listing(dest, "openedx") == {
        "openedx/media/profile-images/abc_50.jpg",
        "scorm/pkg/index.html",
        "reports/nested.csv",
        "with space & ünïcode.txt",
    }
    assert listing(dest, "openedximportexport") == {
        "user_tasks/2026/01/02/course.tar.gz"
    }
    assert listing(dest, "openedxgrades") == {"openedx/media/grades/course/r.csv"}
    assert listing(dest, "openedxuploads") == {
        "submissions_attachments/student/course/item/0"
    }
    assert "source bucket 'leftover'" in out

    # Headers and user metadata come from MinIO's fs.json ...
    head = dest.head_object(
        Bucket="openedxuploads", Key="submissions_attachments/student/course/item/0"
    )
    assert head["ContentType"] == "application/pdf"
    assert head["Metadata"] == {"filename": "essay.pdf", copier.MIGRATED_MARKER: "1"}
    # ... except for import/export, which gets the plugin wrapper's headers.
    tgz = dest.head_object(
        Bucket="openedximportexport", Key="user_tasks/2026/01/02/course.tar.gz"
    )
    assert tgz["ContentType"] == "application/gzip"
    assert "ContentEncoding" not in tgz

    # Idempotent, then a full checksum verification.
    assert copier.run(plan, dest) == copier.EXIT_OK
    assert "copied=0" in capsys.readouterr().out
    assert copier.run(dict(plan, verify=True), dest) == copier.EXIT_OK
