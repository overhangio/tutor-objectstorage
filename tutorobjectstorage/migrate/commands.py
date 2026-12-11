"""`tutor {local,k8s} do objectstorage-migrate` (and friends).

A do-command only yields (service, script) pairs; Tutor renders each script
with Jinja and runs it in `<service>-job`. Because the yield is lazy, the
host-side pre-flight runs first and nothing starts if it finds a problem.
"""

from __future__ import annotations

import base64
import json
import shlex
import signal
import subprocess
import typing as t
import zlib

import click
import importlib_resources
from tutor import config as tutor_config
from tutor import exceptions as tutor_exceptions
from tutor import fmt

from .. import config as plugin_config
from . import copier, preflight

PKG = importlib_resources.files("tutorobjectstorage")
# Inside the job network, rustfs is reached directly: no Caddy/ingress body
# limits, no TLS, no dependency on public DNS.
DESTINATION_ENDPOINT = "http://rustfs:9000"


def is_k8s_context(context: t.Any) -> bool:
    from tutor.commands.k8s import K8sContext

    return isinstance(context, K8sContext)


def compose_project_name(context: t.Any, config: dict[str, t.Any]) -> str:
    from tutor.commands.dev import DevContext

    key = (
        "DEV_PROJECT_NAME" if isinstance(context, DevContext) else "LOCAL_PROJECT_NAME"
    )
    return str(config[key])


def job_containers(project: str, service: str) -> list[str]:
    """The job's containers, running or exited."""
    result = subprocess.run(
        [
            "docker",
            "ps",
            "-aq",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            f"label=com.docker.compose.service={service}",
        ],  # fmt: skip
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.split()


# Ctrl-C, closing the terminal, `kill <tutor pid>`.
STOP_SIGNALS = tuple(
    sig
    for sig in (
        getattr(signal, "SIGINT", None),
        getattr(signal, "SIGTERM", None),
        getattr(signal, "SIGHUP", None),
    )
    if sig is not None
)


def stop_job_on_interrupt(project: str, service: str) -> t.Callable[[], None]:
    """Stop and remove the job container if `tutor` is interrupted or killed.

    `docker compose run -T` forwards no signal to the job, and its `--rm`
    cleanup runs in the compose client, which dies with us. Without this, the
    copy keeps running in the background after Ctrl-C or a closed terminal,
    and its container is left behind when it ends. (SIGKILL can't be caught:
    for that case, MIGRATING.rst says how to clean up by hand.) Returns a
    function that restores the previous handlers.
    """
    previous = {sig: signal.getsignal(sig) for sig in STOP_SIGNALS}

    def restore() -> None:
        for sig, old in previous.items():
            signal.signal(sig, old)

    def handler(signum: int, frame: t.Any) -> None:
        restore()
        ids = job_containers(project, service)
        if ids:
            fmt.echo_alert(
                "objectstorage-migrate: interrupted, stopping the copy job "
                "(finished files are kept; run the migration again to resume)"
            )
            subprocess.run(["docker", "stop", *ids], capture_output=True, check=False)
            subprocess.run(
                ["docker", "rm", "-f", *ids], capture_output=True, check=False
            )
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + signum)

    try:
        for sig in STOP_SIGNALS:
            signal.signal(sig, handler)
    except ValueError:  # not the main thread: leave signals alone
        restore()
        return lambda: None
    return restore


CREDENTIALS_SELECTOR = "app.kubernetes.io/component=objectstorage-credentials"


def apply_credentials_secret(root: str) -> None:
    from tutor.commands.k8s import kubectl_apply

    kubectl_apply(root, "--selector", CREDENTIALS_SELECTOR)


def apply_credentials_secret_if_k8s() -> None:
    """Called before every `tutor ... do` job: apply the Secret when the
    job runs on k8s with the rustfs backend; do nothing otherwise."""
    ctx = click.get_current_context(silent=True)
    obj = ctx.obj if ctx else None  # LocalContext, DevContext or K8sContext
    root = getattr(obj, "root", None)
    if not root or not is_k8s_context(obj):
        return
    config = tutor_config.load(root)
    if config.get("OBJSTORAGE_BACKEND") == "rustfs":
        apply_credentials_secret(root)


def init_script() -> str:
    """The rustfs init task (bucket creation + policies), idempotent."""
    path = PKG / "templates" / "objectstorage" / "tasks" / "objectstorage" / "rustfs.sh"
    return str(path.read_text(encoding="utf-8"))


def build_plan(
    config: dict[str, t.Any],
    source: str,
    is_k8s: bool,
    only: t.Sequence[str] = (),
    dry_run: bool = False,
    verify: bool = False,
    workers: int = 8,
    verbose: bool = False,
    verify_only: bool = False,
) -> dict[str, t.Any]:
    """The non-secret part of the job's input (credentials go in env vars)."""
    plan: dict[str, t.Any] = {
        "from": source,
        "dry_run": dry_run,
        "verify": verify,
        "verify_only": verify_only,
        "verbose": verbose,
        "workers": workers,
        "only": list(only),
        "dest": {
            "endpoint": DESTINATION_ENDPOINT,
            "region": str(config.get("OBJSTORAGE_RUSTFS_REGION") or ""),
        },
        "buckets": {
            key: str(config.get(copier.bucket_config_key(key)) or "")
            for key in copier.BUCKET_KEYS
        },
        "extra_rules": config.get("OBJSTORAGE_MIGRATE_EXTRA_RULES") or [],
    }
    if source == "filesystem":
        plan["sources"] = {
            name: f"/src/{name}"
            for name in preflight.filesystem_sources(config, is_k8s)
        }
    else:
        endpoint = str(config.get("OBJSTORAGE_MIGRATE_MINIO_ENDPOINT") or "")
        plan["minio"] = {"root": "" if endpoint else "/src/minio", "endpoint": endpoint}
    return plan


def build_script(plan: dict[str, t.Any]) -> str:
    """Shell script that runs the copier with the plan in an env var.

    The copier travels as one compressed base64 line: `tutor local do` echoes
    the whole command, and ~900 lines of source made every run's output
    unreadable. Wrapped in {% raw %} because Tutor renders do-scripts with
    Jinja and operator-supplied rules are not templates.
    """
    source = (PKG / "migrate" / "copier.py").read_text(encoding="utf-8")
    plan_json = json.dumps(plan, sort_keys=True)
    if "{% endraw %}" in plan_json:
        raise tutor_exceptions.TutorError("'{% endraw %}' can't appear in the plan")
    payload = base64.b64encode(zlib.compress(source.encode("utf-8"), 9)).decode()
    return (
        "{% raw %}\n"
        f"export {copier.PLAN_ENV}={shlex.quote(plan_json)}\n"
        'python -c "import base64, zlib; '
        f"exec(zlib.decompress(base64.b64decode('{payload}')))\"\n"
        "{% endraw %}"
    )


def fail(problems: list[str]) -> t.NoReturn:
    raise tutor_exceptions.TutorError(
        "objectstorage-migrate pre-flight failed:\n"
        + "\n".join(f"  - {problem}" for problem in problems)
    )


@click.command(
    name="objectstorage-migrate",
    help=(
        "Copy existing files from the local filesystem or from tutor-minio into "
        "the rustfs object storage. Safe to re-run: only new or changed files "
        "are copied, and the source is never modified. See MIGRATING.rst."
    ),
)
@click.option(
    "--from",
    "source",
    type=click.Choice(preflight.SOURCES),
    required=True,
    help="Where the files are now.",
)
@click.option(
    "--only",
    default="",
    metavar="SOURCE[,SOURCE]",
    help="Filesystem only: limit to some of media, media-private, ora2, discovery.",
)
@click.option("--dry-run", is_flag=True, help="Plan and diff only; copy nothing.")
@click.option(
    "--verify",
    is_flag=True,
    help="After copying, compare every planned object by MD5 (slow). Before the "
    "switch only: a copy run after it brings back files Open edX deleted.",
)
@click.option(
    "--verify-only",
    is_flag=True,
    help="Compare by MD5 without copying anything: safe after the switch. "
    "Objects missing from rustfs are reported, never copied back.",
)
@click.option("--workers", type=click.IntRange(1, 64), default=8, show_default=True)
@click.option("--verbose", is_flag=True, help="Print one line per copied object.")
@click.pass_obj
def migrate(
    context: t.Any,
    source: str,
    only: str,
    dry_run: bool,
    verify: bool,
    verify_only: bool,
    workers: int,
    verbose: bool,
) -> t.Iterator[tuple[str, str]]:
    config = tutor_config.load(context.root)
    is_k8s = is_k8s_context(context)
    only_list = [name.strip() for name in only.split(",") if name.strip()]
    problems, notes = preflight.check(context.root, config, source, is_k8s, only_list)
    for note in notes:
        fmt.echo_info(f"objectstorage-migrate: {note}")
    if verify_only and (dry_run or verify):
        problems.append("--verify-only can't be combined with --dry-run or --verify")
    if problems:
        fail(problems)
    if is_k8s:
        fmt.echo_info(
            "objectstorage-migrate: `tutor k8s do` doesn't print job output. Follow it "
            "in another terminal (finished jobs are deleted after 1 hour):\n"
            "    kubectl -n <namespace> logs -f job/$(kubectl -n <namespace> get jobs "
            f"-o name | grep objectstorage-migrate-{source}-job | sort | tail -1 "
            "| cut -d/ -f2)"
        )
    plan = build_plan(
        config,
        source,
        is_k8s,
        only_list,
        dry_run,
        verify,
        workers,
        verbose,
        verify_only=verify_only,
    )
    if not (dry_run or verify_only):
        # Creates missing buckets and sets policies; a dry run changes nothing.
        yield (plugin_config.INIT_SERVICE_NAME, init_script())
    job = f"objectstorage-migrate-{source}"
    if is_k8s:
        yield (job, build_script(plan))
        return
    restore = stop_job_on_interrupt(compose_project_name(context, config), f"{job}-job")
    try:
        yield (job, build_script(plan))
    finally:
        restore()


def build_verify_script(sample: int) -> str:
    """Run verify.py for the LMS and then the CMS, in one LMS job container.

    Both checks always run, and the job fails if either found a problem
    (two separate tasks would stop at the first failure). The LMS job mounts
    both settings packages. The script travels as one compressed base64
    line so `tutor local do` doesn't echo ~140 lines of source.
    """
    path = PKG / "templates" / "objectstorage" / "migrate" / "verify.py"
    source = str(path.read_text(encoding="utf-8"))
    payload = base64.b64encode(zlib.compress(source.encode("utf-8"), 9)).decode()
    return (
        f"export OBJSTORAGE_VERIFY_SAMPLE={sample}\n"
        'code="import base64, zlib; '
        f"exec(zlib.decompress(base64.b64decode('{payload}')))\"\n"
        "status=0\n"
        'OBJSTORAGE_VERIFY_SERVICE=lms ./manage.py lms shell -c "$code" || status=1\n'
        "cms_settings=$(echo \"$DJANGO_SETTINGS_MODULE\" | sed 's/^lms\\./cms./')\n"
        "OBJSTORAGE_VERIFY_SERVICE=cms SERVICE_VARIANT=cms "
        'DJANGO_SETTINGS_MODULE="$cms_settings" '
        './manage.py cms shell -c "$code" || status=1\n'
        "exit $status\n"
    )


@click.command(
    name="objectstorage-verify",
    help=(
        "After cutover, check through Open edX's real storage settings that files "
        "the database refers to exist (profile images, video images/transcripts, "
        "certificate assets, ORA2 attachments, course exports...)."
    ),
)
@click.option(
    "--sample",
    type=click.IntRange(1, 100000),
    default=50,
    show_default=True,
    help="Most recent rows checked per file field.",
)
def verify(sample: int) -> t.Iterator[tuple[str, str]]:
    yield ("lms", build_verify_script(sample))


COMMANDS = [migrate, verify]
