# Run by `tutor {local,k8s} do objectstorage-verify` inside the LMS and CMS
# job containers, through `./manage.py <service> shell -c`. It checks, with
# the REAL Django storages and settings (post-cutover), that files the
# database refers to can be found. That catches anything the migration's
# static rule table got wrong for a customised setup.
#
# Not a template: the do-command passes it through Jinja verbatim.
import os
import sys

from django.apps import apps
from django.core.files.storage import FileSystemStorage
from django.db import models

SERVICE = os.environ.get("OBJSTORAGE_VERIFY_SERVICE", "lms")
SAMPLE = int(os.environ.get("OBJSTORAGE_VERIFY_SAMPLE", "50"))

# Files the migration skips on purpose (one-shot inputs, temporary files).
NOT_MIGRATED = {
    "user_api.bulkuserretirementconfig": "retirement CSV, skipped on purpose",
    "student.bulkunenrollconfiguration": "PII CSV, skipped on purpose",
    "student.bulkchangeenrollmentconfiguration": "PII CSV, skipped on purpose",
    "student.accountrecoveryconfiguration": "PII CSV, skipped on purpose",
    "content_staging.stagedcontentfile": "clipboard staging, skipped on purpose",
    # A missing blob is caught and rebuilt on the next read.
    "block_structure.blockstructuremodel": "block-structure cache, skipped on purpose (rebuilt on demand)",
}
TEMPORARY_PREFIXES = ("olx_import/", "library_restore/", "livedeps/")
# Storages configured only in the CMS settings (import/export wrapper).
CMS_MODELS = {"user_tasks.usertaskartifact"}

rows = []  # (label, checked, missing names, note)


def check_names(label, names, exists, note=""):
    names = [n for n in names if n]
    missing = []
    try:
        for name in names:
            if not exists(name):
                missing.append(name)
    except Exception as exc:  # noqa: BLE001
        rows.append((label, len(names), [], f"ERROR: {exc}"))
        return
    rows.append((label, len(names), missing, note))


def file_fields():
    for model in apps.get_models():
        meta = model._meta
        if meta.proxy or not meta.managed:
            continue
        label = meta.label_lower
        if (SERVICE == "cms") != (label in CMS_MODELS):
            continue
        for field in meta.get_fields():
            if isinstance(field, models.FileField) and field.concrete:
                yield model, field


for model, field in file_fields():
    label = f"{model._meta.label_lower}.{field.name}"
    try:
        names = list(
            model._default_manager.exclude(**{f"{field.name}__isnull": True})
            .exclude(**{field.name: ""})
            .order_by("-pk")
            .values_list(field.name, flat=True)[:SAMPLE]
        )
    except Exception as exc:  # noqa: BLE001 (table missing, etc.)
        rows.append((label, 0, [], f"ERROR: {exc}"))
        continue
    names = [n for n in names if not str(n).startswith(TEMPORARY_PREFIXES)]
    if isinstance(field.storage, FileSystemStorage):
        # The field pins local storage itself, so it never moved. This job has
        # no media volume mounted: exists() would report every file missing.
        rows.append((label, 0, [], "stored on local disk, not checked"))
        continue
    check_names(label, names, field.storage.exists, NOT_MIGRATED.get(model._meta.label_lower, ""))

if SERVICE == "lms":
    # Profile images: not a FileField; names derive from the username.
    try:
        from common.djangoapps.student.models import UserProfile
        from openedx.core.djangoapps.user_api.accounts.image_helpers import (
            get_profile_image_names,
            get_profile_image_storage,
        )

        storage = get_profile_image_storage()
        profiles = (
            UserProfile.objects.filter(profile_image_uploaded_at__isnull=False)
            .select_related("user")
            .order_by("-id")[:SAMPLE]
        )
        names = []
        for profile in profiles:
            sizes = get_profile_image_names(profile.user.username)
            names.append(sizes[max(sizes)])  # the largest rendition
        check_names("profile images", names, storage.exists)
    except Exception as exc:  # noqa: BLE001
        rows.append(("profile images", 0, [], f"ERROR: {exc}"))

    # ORA2 attachments: keys live in the submission answers.
    try:
        from django.conf import settings

        if getattr(settings, "ORA2_FILEUPLOAD_BACKEND", "s3") == "s3":
            from openassessment.fileupload.backends import get_backend
            from openassessment.fileupload.backends.s3 import (
                _connect_to_s3,
                object_exists,
            )
            from submissions.models import Submission

            backend = get_backend()
            conn = _connect_to_s3()
            keys = []
            for submission in Submission.objects.order_by("-id")[: SAMPLE * 10]:
                answer = submission.answer if isinstance(submission.answer, dict) else {}
                keys.extend(k for k in answer.get("file_keys") or [] if k)
                if len(keys) >= SAMPLE:
                    break

            def ora2_exists(key):
                bucket, name = backend._retrieve_parameters(key)
                return object_exists(conn, bucket, name)

            check_names("ORA2 attachments", keys[:SAMPLE], ora2_exists)
    except Exception as exc:  # noqa: BLE001
        rows.append(("ORA2 attachments", 0, [], f"ERROR: {exc}"))

print(f"=== objectstorage-verify ({SERVICE}, up to {SAMPLE} most recent per field)")
unexpected = 0
for label, checked, missing, note in rows:
    if not checked and not note:
        continue
    status = "ok" if not missing else f"MISSING {len(missing)}"
    print(f"{label}: checked={checked} {status}" + (f"  ({note})" if note else ""))
    for name in missing[:5]:
        print(f"    missing: {name}")
    if note.startswith("ERROR"):
        unexpected += 1
    elif missing and "skipped on purpose" not in note:
        unexpected += len(missing)
if unexpected:
    print(f"{unexpected} unexpected problem(s): see MIGRATING.rst, 'Troubleshooting'.")
    sys.exit(1)
print("all referenced files were found")
