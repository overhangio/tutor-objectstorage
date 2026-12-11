"""Host-side pre-flight checks for `do objectstorage-migrate`.

These run on the operator's machine, before any job starts, and fail with
the exact command that fixes each problem. They read the RAW config.yml
(`tutor_config.get_user`), not the merged config: the merged config can't
tell a value persisted by `tutor config save` from one regenerated on every
load, and that difference is exactly what breaks a migration: a secret that
was never saved is regenerated on every load, so Open edX and rustfs end up
with different values.

Checks that need the source data itself (MinIO format, unmapped buckets)
run inside the job instead, because on k8s only the job can see the PVC.
"""

from __future__ import annotations

import os
import typing as t

from tutor import config as tutor_config
from tutor import serialize

from .. import config as plugin_config
from . import copier

SOURCES = ("filesystem", "minio")
LOCAL_PATH_KEYS = {
    "media": "OBJSTORAGE_MIGRATE_MEDIA_PATH",
    "media-private": "OBJSTORAGE_MIGRATE_MEDIA_PRIVATE_PATH",
    "ora2": "OBJSTORAGE_MIGRATE_ORA2_PATH",
    "discovery": "OBJSTORAGE_MIGRATE_DISCOVERY_MEDIA_PATH",
}
K8S_VOLUME_KEYS = {
    "media": "OBJSTORAGE_MIGRATE_K8S_MEDIA_VOLUME",
    "media-private": "OBJSTORAGE_MIGRATE_K8S_MEDIA_PRIVATE_VOLUME",
    "ora2": "OBJSTORAGE_MIGRATE_K8S_ORA2_VOLUME",
    "discovery": "OBJSTORAGE_MIGRATE_K8S_DISCOVERY_MEDIA_VOLUME",
}
MINIO_BUCKET_SUFFIXES = (
    "BUCKET_NAME",
    "FILE_UPLOAD_BUCKET_NAME",
    "VIDEO_UPLOAD_BUCKET_NAME",
    "GRADES_BUCKET_NAME",
    "OPENEDX_LEARNING_BUCKET_NAME",
    "DISCOVERY_BUCKET_NAME",
)
GUIDE = "MIGRATING.rst"
STEP_B = f"{GUIDE}, 'Carry your MinIO settings over' (step B)"


def host_path(root: str, path: str) -> str:
    """Config paths are absolute, or relative to the Tutor root."""
    return path if os.path.isabs(path) else os.path.join(root, path)


def rendered_env_secret(root: str) -> str | None:
    """AWS_SECRET_ACCESS_KEY as rendered into the LMS env, if any."""
    path = os.path.join(root, "env", "apps", "openedx", "config", "lms.env.yml")
    try:
        with open(path, encoding="utf-8") as f:
            data = serialize.load(f.read())
    except OSError:
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("AWS_SECRET_ACCESS_KEY")
    return None if value is None else str(value)


def filesystem_sources(config: dict[str, t.Any], is_k8s: bool) -> list[str]:
    """Filesystem sources the job will mount, in a stable order."""
    sources = []
    for source in copier.FILESYSTEM_SOURCES:
        if source == "discovery" and not config.get("OBJSTORAGE_DISCOVERY_BUCKET_NAME"):
            continue  # discovery not enabled: nothing to migrate, no bucket
        if is_k8s and not config.get(K8S_VOLUME_KEYS[source]):
            continue
        sources.append(source)
    return sources


def check(
    root: str,
    config: dict[str, t.Any],
    source: str,
    is_k8s: bool,
    only: t.Sequence[str] = (),
    user_config: dict[str, t.Any] | None = None,
    env_secret: str | None = None,
    read_env: bool = True,
) -> tuple[list[str], list[str]]:
    """Return (problems, notes). Any problem stops the migration.

    May create missing *default* local source directories (empty), so that
    Docker doesn't create them root-owned when it bind-mounts them.
    """
    problems: list[str] = []
    notes: list[str] = []
    user = tutor_config.get_user(root) if user_config is None else user_config
    if read_env:
        env_secret = rendered_env_secret(root)

    if source not in SOURCES:
        problems.append(f"--from must be one of {SOURCES}")
        return problems, notes
    if config.get("OBJSTORAGE_BACKEND") != "rustfs":
        problems.append(
            "the migration copies into the rustfs backend only, but "
            f"OBJSTORAGE_BACKEND is {config.get('OBJSTORAGE_BACKEND')!r}."
        )
        return problems, notes

    # --- secrets: persisted, equal, and rendered into the env -------------
    persisted = user.get("OBJSTORAGE_AWS_SECRET_ACCESS_KEY")
    openedx = user.get("OPENEDX_AWS_SECRET_ACCESS_KEY")
    if not persisted or not openedx:
        problems.append(
            "the object storage secret is not saved in config.yml yet "
            "(`tutor plugins enable` doesn't persist it). Run one full "
            "`tutor config save` (not --env-only)"
            + (f", as in {STEP_B}." if source == "minio" else ".")
        )
    elif persisted != openedx:
        problems.append(
            "OBJSTORAGE_AWS_SECRET_ACCESS_KEY and OPENEDX_AWS_SECRET_ACCESS_KEY "
            "differ in config.yml, so Open edX and rustfs would use different "
            "secrets. Set both in one save:\n"
            '    tutor config save --set OBJSTORAGE_AWS_SECRET_ACCESS_KEY="$S" '
            '--set OPENEDX_AWS_SECRET_ACCESS_KEY="$S"'
        )
    elif env_secret is not None and env_secret != openedx:
        problems.append(
            "the rendered environment uses a different secret than config.yml "
            "(the last save was skipped or was --env-only). Run "
            "`tutor config save` to re-render it."
        )

    # --- MinIO users: settings carried over (step B) -----------------------
    if source == "minio" and "OBJSTORAGE_BUCKET_NAME" not in user:
        problems.append(
            "OBJSTORAGE_BUCKET_NAME is not set in config.yml: your MinIO bucket "
            f"names and secret were not carried over yet. See {STEP_B}."
        )

    # Customised tutor-minio bucket names stay in config.yml after `plugins
    # disable minio`. A name that wasn't carried over would leave that whole
    # bucket behind (the job only warns about unmapped buckets), so stop here.
    if source == "minio":
        for suffix in MINIO_BUCKET_SUFFIXES:
            old = user.get(f"MINIO_{suffix}")
            new = config.get(f"OBJSTORAGE_{suffix}")
            if old and old != new:
                problems.append(
                    f"MINIO_{suffix}={old} was customised but OBJSTORAGE_{suffix} "
                    f"is {new!r}. Carry it over: tutor config save --set "
                    f"OBJSTORAGE_{suffix}={old} (see {STEP_B})."
                )

    # --- operator rules ----------------------------------------------------
    extra = config.get("OBJSTORAGE_MIGRATE_EXTRA_RULES") or []
    if not isinstance(extra, list):
        problems.append("OBJSTORAGE_MIGRATE_EXTRA_RULES must be a list of rules")
    else:
        for index, rule in enumerate(extra):
            problems.extend(
                copier.validate_rule(rule, f"OBJSTORAGE_MIGRATE_EXTRA_RULES[{index}]")
            )

    # --- sources -----------------------------------------------------------
    if source == "filesystem":
        selected = filesystem_sources(config, is_k8s)
        unknown = [name for name in only if name not in copier.FILESYSTEM_SOURCES]
        if unknown:
            problems.append(
                f"--only: unknown source(s) {unknown}; choose from "
                f"{list(copier.FILESYSTEM_SOURCES)}"
            )
        missing = [
            name for name in only if name not in selected and name not in unknown
        ]
        if missing:
            problems.append(f"--only: source(s) {missing} are not configured")
        if is_k8s and not selected:
            problems.append(
                "no filesystem source volume is configured. Stock Tutor k8s keeps "
                "media inside the pods (lost on restart), so there is usually "
                "nothing to migrate. If you mounted your own PVC, set e.g. "
                "OBJSTORAGE_MIGRATE_K8S_MEDIA_VOLUME=<pvc>[:<subPath>]."
            )
        if not is_k8s:
            for name in selected:
                key = LOCAL_PATH_KEYS[name]
                path = host_path(root, str(config.get(key, "")))
                if os.path.isdir(path):
                    continue
                default = plugin_config.MIGRATE_DEFAULTS[
                    key.removeprefix("OBJSTORAGE_MIGRATE_")
                ]
                if config.get(key) == default:
                    os.makedirs(path, exist_ok=True)
                    notes.append(
                        f"created empty source dir {path} (nothing to copy there)"
                    )
                else:
                    problems.append(f"{key}={config.get(key)}: {path} does not exist")
    else:
        endpoint = config.get("OBJSTORAGE_MIGRATE_MINIO_ENDPOINT")
        if only:
            problems.append("--only applies to --from filesystem only")
        if endpoint:
            if not config.get("OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY"):
                problems.append(
                    "OBJSTORAGE_MIGRATE_MINIO_ENDPOINT is set but "
                    "OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY is empty: set it to the "
                    "running MinIO's root secret."
                )
        elif is_k8s:
            if not config.get("OBJSTORAGE_MIGRATE_K8S_MINIO_VOLUME"):
                problems.append(
                    "set OBJSTORAGE_MIGRATE_MINIO_ENDPOINT (recommended while the "
                    "old minio pod still runs) or OBJSTORAGE_MIGRATE_K8S_MINIO_VOLUME"
                )
            else:
                notes.append(
                    "reading the minio PVC directly: make sure no minio pod still "
                    "mounts it (`kubectl delete deploy minio`), or the job will "
                    "wait forever on a ReadWriteOnce volume."
                )
        else:
            path = host_path(
                root, str(config.get("OBJSTORAGE_MIGRATE_MINIO_DATA_PATH"))
            )
            if not os.path.isdir(path):
                problems.append(
                    f"MinIO data dir {path} does not exist. Set "
                    "OBJSTORAGE_MIGRATE_MINIO_DATA_PATH to where tutor-minio kept "
                    "its data."
                )
    return problems, notes
