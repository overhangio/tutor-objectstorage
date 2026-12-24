"""The do-command, the job script it builds, and the job definitions."""

from __future__ import annotations

import base64
import json
import os
import shlex
import subprocess
import sys
import typing as t
import zlib

import click
import pytest
import yaml
from tutor import env as tutor_env
from tutor import exceptions as tutor_exceptions

from tests.conftest import load_fresh_config, render_for_backend
from tutorobjectstorage.migrate import commands, copier

SECRET = "s3cr3t-value"


def plan_for(source: str = "filesystem", **config_values: t.Any) -> dict[str, t.Any]:
    return commands.build_plan(load_fresh_config(**config_values), source, False)


def test_plan_for_filesystem() -> None:
    plan = plan_for()
    assert plan["sources"] == {
        "media": "/src/media",
        "media-private": "/src/media-private",
        "ora2": "/src/ora2",
    }
    assert plan["dest"]["endpoint"] == "http://rustfs:9000"
    assert plan["buckets"] == {
        "BUCKET": "openedx",
        "FILE_UPLOAD": "openedxuploads",
        "VIDEO_UPLOAD": "openedxvideos",
        "GRADES": "openedxgrades",
        "OPENEDX_LEARNING": "openedxlearning",
        "IMPORT_EXPORT": "openedximportexport",
        "DISCOVERY": "",
        "LIVEDEPS": "",
    }
    plan = plan_for(OBJSTORAGE_DISCOVERY_BUCKET_NAME="discoveryuploads")
    assert plan["sources"]["discovery"] == "/src/discovery"


def test_plan_for_minio() -> None:
    assert plan_for("minio")["minio"] == {"root": "/src/minio", "endpoint": ""}
    plan = plan_for("minio", OBJSTORAGE_MIGRATE_MINIO_ENDPOINT="http://minio:9000")
    assert plan["minio"] == {"root": "", "endpoint": "http://minio:9000"}


def test_script_survives_jinja_rendering() -> None:
    config = load_fresh_config()
    plan = commands.build_plan(config, "filesystem", False)
    plan["extra_rules"] = [{"source": "media", "match": "{{ x }}/**", "action": "skip"}]
    rendered = tutor_env.render_str(config, commands.build_script(plan))
    source = open(copier.__file__, encoding="utf-8").read()
    payload = rendered.split("b64decode('", 1)[1].split("'", 1)[0]
    assert zlib.decompress(base64.b64decode(payload)).decode() == source
    assert "{{ x }}/**" in rendered  # operator rules are not templates
    assert len(rendered.splitlines()) <= 4  # compact: `tutor local do` echoes it


def test_script_runs_the_copier(tmp_path: t.Any) -> None:
    """Execute the rendered script with sh, like the job runner does."""
    config = load_fresh_config()
    plan = commands.build_plan(config, "filesystem", False)
    plan["sources"] = {"media": str(tmp_path / "missing")}
    script = tutor_env.render_str(config, commands.build_script(plan)).strip()
    bindir = os.path.dirname(sys.executable)  # provides `python`
    result = subprocess.run(
        ["sh", "-e", "-c", script],
        capture_output=True,
        text=True,
        env={"PATH": f"{bindir}:/usr/bin:/bin"},
        check=False,
    )
    assert result.returncode == copier.EXIT_PREFLIGHT, result.stderr
    assert "is not a directory" in result.stdout


def test_no_secret_in_the_script() -> None:
    config = load_fresh_config(
        OBJSTORAGE_AWS_SECRET_ACCESS_KEY=SECRET,
        OBJSTORAGE_MIGRATE_MINIO_ENDPOINT="http://minio:9000",
        OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY=SECRET,
    )
    for source in ("filesystem", "minio"):
        script = commands.build_script(commands.build_plan(config, source, False))
        assert SECRET not in script


def test_plan_is_shell_quoted() -> None:
    config = load_fresh_config()
    plan = commands.build_plan(config, "filesystem", False)
    plan["extra_rules"] = [{"source": "media", "match": "it's/**", "action": "skip"}]
    script = commands.build_script(plan)
    line = next(x for x in script.splitlines() if x.startswith("export "))
    value = shlex.split(line[len("export ") :])[0].split("=", 1)[1]
    assert json.loads(value)["extra_rules"][0]["match"] == "it's/**"


# --- job definitions ---------------------------------------------------------


def jobs(cfg: dict[str, t.Any]) -> dict[str, t.Any]:
    rendered = tutor_env.Renderer(cfg).patch("local-docker-compose-jobs-services")
    return yaml.safe_load(rendered) or {}


def test_local_jobs_render_for_rustfs(base_config: dict[str, t.Any]) -> None:
    services = jobs(render_for_backend(base_config, "rustfs"))
    fs = services["objectstorage-migrate-filesystem-job"]
    assert fs["volumes"] == [
        "../../data/openedx-media:/src/media:ro,z",
        "../../data/openedx-media-private:/src/media-private:ro,z",
        "../../data/lms/ora2:/src/ora2:ro,z",
    ]
    assert fs["depends_on"] == ["rustfs"]
    assert "user" not in fs
    minio = services["objectstorage-migrate-minio-job"]
    assert minio["volumes"] == ["../../data/minio:/src/minio:ro,z"]
    assert "OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY" not in minio["environment"]


def test_local_jobs_honour_overrides(base_config: dict[str, t.Any]) -> None:
    services = jobs(
        render_for_backend(
            base_config,
            "rustfs",
            OBJSTORAGE_MIGRATE_MEDIA_PATH="/srv/media",
            OBJSTORAGE_MIGRATE_RUN_AS_ROOT=True,
            OBJSTORAGE_DISCOVERY_BUCKET_NAME="discoveryuploads",
            OBJSTORAGE_MIGRATE_MINIO_ENDPOINT="http://minio:9000",
            OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY=SECRET,
        )
    )
    fs = services["objectstorage-migrate-filesystem-job"]
    assert fs["volumes"][0] == "/srv/media:/src/media:ro,z"
    assert "../../data/discovery/media:/src/discovery:ro,z" in fs["volumes"]
    assert fs["user"] == "0"
    minio = services["objectstorage-migrate-minio-job"]
    assert "volumes" not in minio  # endpoint reader: nothing to mount
    assert minio["environment"]["OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY"] == SECRET


@pytest.mark.parametrize("backend", ["azure", "external_s3"])
def test_no_migrate_jobs_on_other_backends(
    base_config: dict[str, t.Any], backend: str
) -> None:
    # Their depends_on: [rustfs] would make the whole compose project invalid
    # and break every `tutor local do` on these backends.
    services = jobs(render_for_backend(base_config, backend))
    assert not any(name.startswith("objectstorage-migrate") for name in services)


# --- the click command ---------------------------------------------------------


class LocalContext:
    def __init__(self, root: str) -> None:
        self.root = root


def invoke(root: str, *args: str) -> list[tuple[str, str]]:
    ctx = click.Context(commands.migrate, obj=LocalContext(root))
    with ctx:
        params = commands.migrate.make_context(
            "objectstorage-migrate", list(args), parent=ctx
        ).params
        return list(ctx.invoke(commands.migrate.callback, **params))  # type: ignore[arg-type]


def write_root(tmp_path: t.Any, **values: t.Any) -> str:
    root = str(tmp_path)
    config = {
        "OBJSTORAGE_AWS_SECRET_ACCESS_KEY": SECRET,
        "OPENEDX_AWS_SECRET_ACCESS_KEY": SECRET,
        "OBJSTORAGE_BUCKET_NAME": "openedx",
    }
    config.update(values)
    with open(os.path.join(root, "config.yml"), "w", encoding="utf-8") as f:
        yaml.safe_dump(config, f)
    return root


def test_command_yields_init_then_copier(tmp_path: t.Any) -> None:
    root = write_root(tmp_path)
    tasks = invoke(root, "--from", "filesystem")
    assert [service for service, _ in tasks] == [
        "objectstorage",
        "objectstorage-migrate-filesystem",
    ]
    assert "rc mb --ignore-existing" in tasks[0][1]
    # A dry run changes nothing: no init step (it creates buckets/policies).
    tasks = invoke(root, "--from", "filesystem", "--dry-run")
    assert [service for service, _ in tasks] == ["objectstorage-migrate-filesystem"]
    assert '"dry_run": true' in tasks[0][1]


def test_command_stops_on_preflight_problems(tmp_path: t.Any) -> None:
    root = write_root(tmp_path, OPENEDX_AWS_SECRET_ACCESS_KEY="other")
    with pytest.raises(tutor_exceptions.TutorError, match="pre-flight failed"):
        invoke(root, "--from", "filesystem")


def k8s_jobs(cfg: dict[str, t.Any]) -> dict[str, t.Any]:
    rendered = tutor_env.Renderer(cfg).patch("k8s-jobs")
    return {
        doc["metadata"]["name"]: doc
        for doc in yaml.safe_load_all(rendered)
        if doc and doc.get("kind") == "Job"
    }


def pod(job: dict[str, t.Any]) -> dict[str, t.Any]:
    spec: dict[str, t.Any] = job["spec"]["template"]["spec"]
    return spec


def test_k8s_jobs_mount_only_configured_volumes(base_config: dict[str, t.Any]) -> None:
    jobs_ = k8s_jobs(
        render_for_backend(
            base_config,
            "rustfs",
            OBJSTORAGE_MIGRATE_K8S_MEDIA_VOLUME="shared:openedx/media",
            OBJSTORAGE_MIGRATE_K8S_ORA2_VOLUME="ora2",
        )
    )
    fs = pod(jobs_["objectstorage-migrate-filesystem-job"])
    assert [(v["name"], v["persistentVolumeClaim"]) for v in fs["volumes"]] == [
        ("src-media", {"claimName": "shared", "readOnly": True}),
        ("src-ora2", {"claimName": "ora2", "readOnly": True}),
    ]
    container = fs["containers"][0]
    assert container["command"] == []  # Tutor turns this into `sh -e -c`
    assert container["volumeMounts"] == [
        {"name": "src-media", "mountPath": "/src/media", "readOnly": True,
         "subPath": "openedx/media"},
        {"name": "src-ora2", "mountPath": "/src/ora2", "readOnly": True},
    ]  # fmt: skip
    assert "securityContext" not in fs
    labels = jobs_["objectstorage-migrate-filesystem-job"]["metadata"]["labels"]
    assert labels == {"app.kubernetes.io/component": "job"}  # never applied by start


def test_k8s_minio_job_pvc_or_endpoint(base_config: dict[str, t.Any]) -> None:
    jobs_ = k8s_jobs(render_for_backend(base_config, "rustfs"))
    minio = pod(jobs_["objectstorage-migrate-minio-job"])
    assert minio["volumes"][0]["persistentVolumeClaim"]["claimName"] == "minio"
    jobs_ = k8s_jobs(
        render_for_backend(
            base_config,
            "rustfs",
            OBJSTORAGE_MIGRATE_MINIO_ENDPOINT="http://minio:9000",
            OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY=SECRET,
            OBJSTORAGE_MIGRATE_RUN_AS_ROOT=True,
        )
    )
    minio = pod(jobs_["objectstorage-migrate-minio-job"])
    assert "volumes" not in minio  # no RWO conflict with the running minio pod
    env = {
        e["name"]: e["valueFrom"]["secretKeyRef"] for e in minio["containers"][0]["env"]
    }
    assert env["OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY"] == {
        "name": "objectstorage-credentials",
        "key": "migrate-minio-secret-key",
    }
    assert minio["securityContext"] == {"runAsUser": 0}


def test_credentials_never_appear_in_k8s_specs_or_the_init_script(
    base_config: dict[str, t.Any],
) -> None:
    """Secrets live in one k8s Secret and reach every container through
    secretKeyRef, so `kubectl get job/deploy -o yaml`, the init script and
    `tutor ... do` output never contain them."""
    cfg = render_for_backend(
        base_config,
        "rustfs",
        OBJSTORAGE_MIGRATE_MINIO_ENDPOINT="http://minio:9000",
        OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY=SECRET,
    )
    renderer = tutor_env.Renderer(cfg)
    secret = cfg["OPENEDX_AWS_SECRET_ACCESS_KEY"]
    for patch in ("k8s-jobs", "k8s-deployments"):
        rendered = renderer.patch(patch)
        assert secret not in rendered, patch
        assert SECRET not in rendered, patch
    init = renderer.render_str(commands.init_script())
    assert secret not in init
    assert '"$OBJSTORAGE_RUSTFS_SECRET_KEY"' in init

    kust = yaml.safe_load(renderer.patch("kustomization"))
    (gen,) = kust["secretGenerator"]
    assert gen["name"] == "objectstorage-credentials"
    assert gen["options"]["labels"] == {
        "app.kubernetes.io/name": "rustfs",
        "app.kubernetes.io/component": "objectstorage-credentials",
    }
    assert gen["literals"] == [
        "access-key=" + cfg["OPENEDX_AWS_ACCESS_KEY"],
        "secret-key=" + secret,
        "migrate-minio-secret-key=" + SECRET,
    ]
    assert not [
        d
        for d in yaml.safe_load_all(renderer.patch("k8s-services"))
        if d and d["kind"] == "Secret"
    ]
    init_job = pod(k8s_jobs(cfg)["objectstorage-job"])["containers"][0]
    refs = {e["name"]: e["valueFrom"]["secretKeyRef"]["key"] for e in init_job["env"]}
    assert refs == {
        "OBJSTORAGE_RUSTFS_ACCESS_KEY": "access-key",
        "OBJSTORAGE_RUSTFS_SECRET_KEY": "secret-key",
    }


def test_local_init_job_gets_credentials_from_its_environment(
    base_config: dict[str, t.Any],
) -> None:
    cfg = render_for_backend(base_config, "rustfs")
    services = jobs(cfg)
    env = services["objectstorage-job"]["environment"]
    assert env["OBJSTORAGE_RUSTFS_SECRET_KEY"] == cfg["OPENEDX_AWS_SECRET_ACCESS_KEY"]
    assert env["OBJSTORAGE_RUSTFS_ACCESS_KEY"] == cfg["OPENEDX_AWS_ACCESS_KEY"]


def test_k8s_migrate_applies_only_the_credentials_secret(
    tmp_path: t.Any, monkeypatch: t.Any
) -> None:
    calls: list[tuple[str, ...]] = []
    import tutor.commands.k8s as k8s_commands

    monkeypatch.setattr(
        k8s_commands, "kubectl_apply", lambda root, *args, **kw: calls.append(args)
    )
    commands.apply_credentials_secret(str(tmp_path))
    assert calls == [("--selector", commands.CREDENTIALS_SELECTOR)]


@pytest.mark.parametrize("backend", ["azure", "external_s3"])
def test_no_k8s_migrate_jobs_on_other_backends(
    base_config: dict[str, t.Any], backend: str
) -> None:
    names = k8s_jobs(render_for_backend(base_config, backend))
    assert not any(name.startswith("objectstorage-migrate") for name in names)


# --- objectstorage-verify -----------------------------------------------------


def test_verify_runs_lms_and_cms_checks_in_one_job() -> None:
    """Both checks run even if the first fails (two tasks would stop at the
    first failure); the job fails if either did."""
    ctx = click.Context(commands.verify)
    with ctx:
        tasks = list(ctx.invoke(commands.verify.callback, sample=7))  # type: ignore[arg-type]
    assert [service for service, _ in tasks] == ["lms"]
    script = tasks[0][1]
    assert "OBJSTORAGE_VERIFY_SAMPLE=7" in script
    assert './manage.py lms shell -c "$code" || status=1' in script
    assert './manage.py cms shell -c "$code" || status=1' in script
    assert script.rstrip().endswith("exit $status")


def test_verify_script_keeps_going_and_fails_if_either_check_failed(
    tmp_path: t.Any,
) -> None:
    """Run the real script with a fake manage.py: lms fails, cms still runs
    (with cms settings), and the job exits 1."""
    fake = tmp_path / "manage.py"
    fake.write_text(
        "#!/bin/sh\n"
        'echo "$1 $OBJSTORAGE_VERIFY_SERVICE $DJANGO_SETTINGS_MODULE" >> ran.txt\n'
        '[ "$1" = cms ]\n'
    )
    fake.chmod(0o755)
    env = dict(os.environ, DJANGO_SETTINGS_MODULE="lms.envs.tutor.production")
    result = subprocess.run(
        ["sh", "-e", "-c", commands.build_verify_script(5)], cwd=tmp_path, env=env
    )
    assert result.returncode == 1
    assert (tmp_path / "ran.txt").read_text().splitlines() == [
        "lms lms lms.envs.tutor.production",
        "cms cms cms.envs.tutor.production",
    ]


VERIFY_PY = os.path.join(
    os.path.dirname(commands.__file__), "..", "templates", "objectstorage",
    "migrate", "verify.py",
)  # fmt: skip


def test_verify_script_is_one_compact_line_that_survives_jinja(
    base_config: dict[str, t.Any],
) -> None:
    script = tutor_env.render_str(base_config, commands.build_verify_script(5))
    source = open(VERIFY_PY, encoding="utf-8").read()
    assert len(script.splitlines()) == 7  # short lines plus one payload line
    payload = script.split("b64decode('", 1)[1].split("'", 1)[0]
    assert zlib.decompress(base64.b64decode(payload)).decode() == source
    compile(source, "verify.py", "exec")


def test_verify_script_reaches_manage_py_intact_through_sh(
    base_config: dict[str, t.Any], tmp_path: t.Any
) -> None:
    """sh hands manage.py a -c argument that runs exactly verify.py."""
    script = tutor_env.render_str(base_config, commands.build_verify_script(5))
    fake = tmp_path / "manage.py"
    fake.write_text('#!/bin/sh\nprintf "%s" "$4" > "$(dirname "$0")/got.py"\n')
    fake.chmod(0o755)
    subprocess.run(["sh", "-e", "-c", script], cwd=tmp_path, check=True)
    command = (tmp_path / "got.py").read_text()
    payload = command.split("b64decode('", 1)[1].split("'", 1)[0]
    expected = open(VERIFY_PY, encoding="utf-8").read()
    assert zlib.decompress(base64.b64decode(payload)).decode() == expected
    compile(command, "<shell -c>", "exec")


@pytest.mark.parametrize("signame", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_interrupt_stops_and_removes_the_local_job_container(
    monkeypatch: t.Any, signame: str
) -> None:
    import signal

    sig = getattr(signal, signame)
    calls: list[list[str]] = []
    monkeypatch.setattr(commands, "job_containers", lambda project, service: ["abc123"])
    monkeypatch.setattr(
        commands.subprocess, "run", lambda args, **kw: calls.append(list(args))
    )
    before = {s: signal.getsignal(s) for s in commands.STOP_SIGNALS}
    restore = commands.stop_job_on_interrupt("proj", "objectstorage-migrate-minio-job")
    handler = signal.getsignal(sig)
    assert callable(handler) and handler is not before[sig]
    expected = KeyboardInterrupt if signame == "SIGINT" else SystemExit
    with pytest.raises(expected):
        handler(sig, None)
    assert calls == [["docker", "stop", "abc123"], ["docker", "rm", "-f", "abc123"]]
    # The handlers remove themselves, and restore() is harmless afterwards.
    assert {s: signal.getsignal(s) for s in commands.STOP_SIGNALS} == before
    restore()
    assert {s: signal.getsignal(s) for s in commands.STOP_SIGNALS} == before


def test_job_containers_filters_by_project_and_service(
    monkeypatch: t.Any,
) -> None:
    seen: list[list[str]] = []

    class Result:
        stdout = "a1\nb2\n"

    def fake_run(args: list[str], **kw: t.Any) -> Result:
        seen.append(args)
        return Result()

    monkeypatch.setattr(commands.subprocess, "run", fake_run)
    assert commands.job_containers("p", "s-job") == ["a1", "b2"]
    assert "-aq" in seen[0]
    assert "label=com.docker.compose.project=p" in seen[0]
    assert "label=com.docker.compose.service=s-job" in seen[0]


def test_credentials_change_rolls_rustfs_through_kustomize(
    base_config: dict[str, t.Any], tmp_path: t.Any
) -> None:
    """With the real `kubectl kustomize`: the Secret's name carries a content
    hash, every secretKeyRef points at it, and new credentials give a new
    name, so the rustfs pod template changes and the pod rolls."""
    import shutil

    import tutor.commands.compose  # noqa: F401  (registers the iter_mounts filter)

    if not shutil.which("kubectl"):
        pytest.skip("kubectl not installed")

    def rendered_names(secret_value: str) -> set[str]:
        root = tmp_path / secret_value
        cfg = render_for_backend(
            base_config,
            "rustfs",
            OPENEDX_AWS_SECRET_ACCESS_KEY=secret_value,
            OBJSTORAGE_AWS_SECRET_ACCESS_KEY=secret_value,
        )
        tutor_env.save(str(root), cfg)
        out = subprocess.run(
            ["kubectl", "kustomize", str(root / "env")],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        docs = [d for d in yaml.safe_load_all(out) if d]
        secret_names = {
            d["metadata"]["name"]
            for d in docs
            if d["kind"] == "Secret"
            and d["metadata"]["name"].startswith("objectstorage-credentials")
        }
        refs = set()
        for d in docs:
            if d["kind"] not in ("Deployment", "Job"):
                continue
            for c in d["spec"]["template"]["spec"]["containers"]:
                for e in c.get("env", []):
                    ref = (e.get("valueFrom") or {}).get("secretKeyRef")
                    if ref and ref["name"].startswith("objectstorage-credentials"):
                        refs.add(ref["name"])
        assert len(secret_names) == 1 and refs == secret_names, (secret_names, refs)
        return secret_names

    first = rendered_names("first-secret-value-0123")
    second = rendered_names("second-secret-value-0123")
    assert first != second
    assert all(name != "objectstorage-credentials" for name in first | second)


def test_k8s_do_jobs_apply_the_credentials_secret_first(monkeypatch: t.Any) -> None:
    """The DO_JOB hook applies the Secret for any `tutor k8s do` job (init
    included) on the rustfs backend, and does nothing elsewhere."""
    from tutor.commands.k8s import K8sContext
    from tutor.commands.local import LocalContext

    applied: list[str] = []
    monkeypatch.setattr(commands, "apply_credentials_secret", applied.append)
    backend = {"OBJSTORAGE_BACKEND": "rustfs"}
    monkeypatch.setattr(commands.tutor_config, "load", lambda root: backend)

    for obj, expected in ((K8sContext("/r"), ["/r"]), (LocalContext("/r"), [])):
        applied.clear()
        with click.Context(click.Command("init"), obj=obj):
            commands.apply_credentials_secret_if_k8s()
        assert applied == expected
    backend["OBJSTORAGE_BACKEND"] = "azure"
    applied.clear()
    with click.Context(click.Command("init"), obj=K8sContext("/r")):
        commands.apply_credentials_secret_if_k8s()
    assert applied == []


def test_verify_does_not_report_fields_that_pin_local_storage() -> None:
    """The verify job mounts no media volume, so exists() on a field with its
    own FileSystemStorage would always be False: a false "MISSING"."""
    source = open(VERIFY_PY, encoding="utf-8").read()
    guard = source.index("isinstance(field.storage, FileSystemStorage)")
    assert guard < source.index("field.storage.exists")
