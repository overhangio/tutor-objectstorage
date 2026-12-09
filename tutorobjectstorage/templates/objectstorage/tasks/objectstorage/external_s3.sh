{% if OBJSTORAGE_BACKEND == "external_s3" %}
# This backend provisions nothing automatically: different S3-compatible
# providers have genuinely different ACL/CLI semantics, so - matching
# tutor-contrib-s3's existing philosophy - buckets are assumed to already
# exist, created and access-controlled out-of-band by the operator. See
# the README's "Using an external S3-compatible provider" section.
#
# This is a visible, documented no-op rather than silence: without an
# explicit message here, `tutor local do init`'s own output would
# otherwise look like something failed to run rather than like a
# deliberate design choice.
echo "objectstorage: OBJSTORAGE_BACKEND=external_s3, so no buckets are provisioned automatically."
echo "Create these yourself before Open edX writes to them:"
echo "  - {{ OBJSTORAGE_BUCKET_NAME }}"
echo "  - {{ OBJSTORAGE_FILE_UPLOAD_BUCKET_NAME }}"
echo "  - {{ OBJSTORAGE_VIDEO_UPLOAD_BUCKET_NAME }}"
echo "  - {{ OBJSTORAGE_GRADES_BUCKET_NAME }}"
echo "  - {{ OBJSTORAGE_OPENEDX_LEARNING_BUCKET_NAME }}"
echo "  - {{ OBJSTORAGE_IMPORT_EXPORT_BUCKET_NAME }} (private - course exports/imports, block-structure cache)"
{% if OBJSTORAGE_LIVEDEPS_BUCKET_NAME %}
echo "  - {{ OBJSTORAGE_LIVEDEPS_BUCKET_NAME }} (private - tutor-livedeps package archive)"
{% endif %}
{% if OBJSTORAGE_DISCOVERY_BUCKET_NAME %}
echo "  - {{ OBJSTORAGE_DISCOVERY_BUCKET_NAME }}"
{% endif %}
echo "Public buckets ({{ OBJSTORAGE_BUCKET_NAME }}{% if OBJSTORAGE_DISCOVERY_BUCKET_NAME %}, {{ OBJSTORAGE_DISCOVERY_BUCKET_NAME }}{% endif %}) must allow anonymous read of objects only - NOT bucket listing. On GCS use roles/storage.legacyObjectReader for allUsers (objectViewer also grants listing). All other buckets must be fully private."
echo "See the tutor-objectstorage README's external_s3 setup section."
{% endif %}
