"""Host-side pre-flight checks for `do objectstorage-migrate`."""

from __future__ import annotations

import os
import typing as t

import pytest

from tests.conftest import load_fresh_config
from tutorobjectstorage.migrate import preflight

SECRET = "s3cr3t"


def good_user(**extra: t.Any) -> dict[str, t.Any]:
    user = {
        "OBJSTORAGE_AWS_SECRET_ACCESS_KEY": SECRET,
        "OPENEDX_AWS_SECRET_ACCESS_KEY": SECRET,
        "OBJSTORAGE_BUCKET_NAME": "openedx",
    }
    user.update(extra)
    return user


def run(
    root: str,
    source: str = "filesystem",
    is_k8s: bool = False,
    only: t.Sequence[str] = (),
    user: dict[str, t.Any] | None = None,
    env_secret: str | None = SECRET,
    **config_values: t.Any,
) -> tuple[list[str], list[str]]:
    config = load_fresh_config(**config_values)
    return preflight.check(
        root,
        config,
        source,
        is_k8s,
        only=only,
        user_config=good_user() if user is None else user,
        env_secret=env_secret,
        read_env=False,
    )


def joined(problems: list[str]) -> str:
    return "\n".join(problems)


def test_clean_filesystem_run_creates_missing_default_dirs(tmp_path: t.Any) -> None:
    problems, notes = run(str(tmp_path))
    assert problems == []
    assert os.path.isdir(tmp_path / "data/openedx-media")
    assert os.path.isdir(tmp_path / "data/lms/ora2")
    assert any("created empty source dir" in note for note in notes)


def test_missing_custom_path_is_an_error(tmp_path: t.Any) -> None:
    problems, _ = run(str(tmp_path), OBJSTORAGE_MIGRATE_MEDIA_PATH="/does/not/exist")
    assert "OBJSTORAGE_MIGRATE_MEDIA_PATH" in joined(problems)
    assert not os.path.exists("/does/not/exist")


def test_secret_not_persisted(tmp_path: t.Any) -> None:
    user = good_user()
    del user["OBJSTORAGE_AWS_SECRET_ACCESS_KEY"]
    problems, _ = run(str(tmp_path), user=user)
    assert "not saved in config.yml" in joined(problems)


def test_secrets_differ(tmp_path: t.Any) -> None:
    user = good_user(OPENEDX_AWS_SECRET_ACCESS_KEY="frozen-old-value")
    problems, _ = run(str(tmp_path), user=user)
    assert "differ in config.yml" in joined(problems)


def test_stale_env(tmp_path: t.Any) -> None:
    problems, _ = run(str(tmp_path), env_secret="older")
    assert "rendered environment" in joined(problems)


def test_minio_requires_step_b(tmp_path: t.Any) -> None:
    os.makedirs(tmp_path / "data/minio")
    user = good_user()
    del user["OBJSTORAGE_BUCKET_NAME"]
    problems, _ = run(str(tmp_path), source="minio", user=user)
    assert "step B" in joined(problems)


def test_minio_local_data_dir(tmp_path: t.Any) -> None:
    problems, _ = run(str(tmp_path), source="minio")
    assert "data/minio does not exist" in joined(problems)
    os.makedirs(tmp_path / "data/minio")
    problems, _ = run(str(tmp_path), source="minio")
    assert problems == []


def test_minio_endpoint_needs_a_secret(tmp_path: t.Any) -> None:
    problems, _ = run(
        str(tmp_path),
        source="minio",
        OBJSTORAGE_MIGRATE_MINIO_ENDPOINT="http://minio:9000",
    )
    assert "MINIO_SECRET_KEY is empty" in joined(problems)
    problems, _ = run(
        str(tmp_path),
        source="minio",
        OBJSTORAGE_MIGRATE_MINIO_ENDPOINT="http://minio:9000",
        MINIO_AWS_SECRET_ACCESS_KEY="left-by-tutor-minio",
    )
    assert problems == []  # the secret defaults to tutor-minio's leftover value


def test_k8s_filesystem_needs_a_volume(tmp_path: t.Any) -> None:
    problems, _ = run(str(tmp_path), is_k8s=True)
    assert "no filesystem source volume" in joined(problems)
    problems, _ = run(
        str(tmp_path), is_k8s=True, OBJSTORAGE_MIGRATE_K8S_MEDIA_VOLUME="media:sub"
    )
    assert problems == []


def test_k8s_minio_pvc_reader_warns_about_rwo(tmp_path: t.Any) -> None:
    problems, notes = run(str(tmp_path), source="minio", is_k8s=True)
    assert problems == []
    assert any("ReadWriteOnce" in note for note in notes)


def test_only_validation(tmp_path: t.Any) -> None:
    problems, _ = run(str(tmp_path), only=["nope"])
    assert "unknown source" in joined(problems)
    problems, _ = run(str(tmp_path), only=["discovery"])  # discovery not enabled
    assert "not configured" in joined(problems)
    problems, _ = run(str(tmp_path), only=["ora2"])
    assert problems == []


def test_other_backends_are_refused(tmp_path: t.Any) -> None:
    problems, _ = run(str(tmp_path), OBJSTORAGE_BACKEND="external_s3")
    assert "rustfs backend only" in joined(problems)


def test_invalid_extra_rules(tmp_path: t.Any) -> None:
    problems, _ = run(
        str(tmp_path),
        OBJSTORAGE_MIGRATE_EXTRA_RULES=[{"source": "media", "action": "copy"}],
    )
    assert "EXTRA_RULES[0]" in joined(problems)


def test_rendered_env_secret(tmp_path: t.Any) -> None:
    assert preflight.rendered_env_secret(str(tmp_path)) is None
    path = tmp_path / "env/apps/openedx/config"
    os.makedirs(path)
    (path / "lms.env.yml").write_text('AWS_SECRET_ACCESS_KEY: "abc"\nOTHER: 1\n')
    assert preflight.rendered_env_secret(str(tmp_path)) == "abc"


@pytest.mark.parametrize("is_k8s", [False, True])
def test_discovery_source_follows_the_plugin(is_k8s: bool) -> None:
    config = load_fresh_config(
        OBJSTORAGE_DISCOVERY_BUCKET_NAME="discoveryuploads",
        OBJSTORAGE_MIGRATE_K8S_DISCOVERY_MEDIA_VOLUME="disc",
    )
    assert "discovery" in preflight.filesystem_sources(config, is_k8s)
    config = load_fresh_config()
    assert "discovery" not in preflight.filesystem_sources(config, is_k8s)


def test_customised_minio_bucket_must_be_carried_over(tmp_path: t.Any) -> None:
    os.makedirs(tmp_path / "data/minio")
    user = good_user(MINIO_GRADES_BUCKET_NAME="mygrades")
    problems, _ = run(str(tmp_path), source="minio", user=user)
    assert "MINIO_GRADES_BUCKET_NAME=mygrades" in joined(problems)
    problems, _ = run(
        str(tmp_path),
        source="minio",
        user=user,
        OBJSTORAGE_GRADES_BUCKET_NAME="mygrades",
    )
    assert problems == []
