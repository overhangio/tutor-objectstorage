{% if OBJSTORAGE_BACKEND == "rustfs" %}
# Provision buckets on RustFS.
#
# Uses `rc`, RustFS's own S3-compatible CLI (see the
# OBJSTORAGE_RUSTFS_RC_DOCKER_IMAGE setting). The alias name is local to
# `rc` and has no bearing on how Open edX reaches the store — that goes
# through OBJSTORAGE_RUSTFS_HOST.
#
# This task is idempotent: `rc mb --ignore-existing` and `rc anonymous
# set` can both be re-run safely.
#
# The credentials come from the job's environment (a k8s Secret, or the
# compose service's environment), so they never appear in the rendered
# script, `tutor ... do` output, `ps`, or `kubectl get job -o yaml`.
rc alias set rustfs http://rustfs:9000 "$OBJSTORAGE_RUSTFS_ACCESS_KEY" "$OBJSTORAGE_RUSTFS_SECRET_KEY"

rc mb --ignore-existing rustfs/{{ OBJSTORAGE_BUCKET_NAME }}
rc mb --ignore-existing rustfs/{{ OBJSTORAGE_FILE_UPLOAD_BUCKET_NAME }}
rc mb --ignore-existing rustfs/{{ OBJSTORAGE_VIDEO_UPLOAD_BUCKET_NAME }}
rc mb --ignore-existing rustfs/{{ OBJSTORAGE_GRADES_BUCKET_NAME }}
rc mb --ignore-existing rustfs/{{ OBJSTORAGE_OPENEDX_LEARNING_BUCKET_NAME }}
# Private bucket for course import/export artifacts and the block-structure
# cache. No anonymous policy is applied below, so it stays private.
rc mb --ignore-existing rustfs/{{ OBJSTORAGE_IMPORT_EXPORT_BUCKET_NAME }}
{% if OBJSTORAGE_LIVEDEPS_BUCKET_NAME %}
# Private bucket for tutor-livedeps' package archive, only when that plugin
# is enabled. No anonymous policy is applied, so it stays private.
rc mb --ignore-existing rustfs/{{ OBJSTORAGE_LIVEDEPS_BUCKET_NAME }}
{% endif %}

# Grant anonymous access to a bucket as GET-only (s3:GetObject), NOT the
# `download` preset.
#
# `rc anonymous set download` also grants s3:ListBucket, which lets anyone
# who can reach OBJSTORAGE_RUSTFS_HOST enumerate every key in the bucket -
# hashed profile-image filenames, the course-structure cache, anything else
# that lands here - without credentials. An explicit GetObject-only policy
# gives browsers the read access they need (forum/profile images) while
# denying listing. `public` is worse still: in rc's vocabulary it means
# read *and write*. `set-json` replaces the whole bucket policy, so this is
# idempotent on re-run.
objstorage_set_public_read_only() {
    _bucket="$1"
    cat > /tmp/objstorage-anon-policy.json <<POLICY
{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"AWS":["*"]},"Action":["s3:GetObject"],"Resource":["arn:aws:s3:::${_bucket}/*"]}]}
POLICY
    rc anonymous set-json /tmp/objstorage-anon-policy.json "rustfs/${_bucket}"
}

# The common bucket is world-readable (forum/profile images served to
# browsers), but not listable.
objstorage_set_public_read_only {{ OBJSTORAGE_BUCKET_NAME }}

# Discovery bucket, only when the discovery plugin is enabled.
{% if OBJSTORAGE_DISCOVERY_BUCKET_NAME %}
rc mb --ignore-existing rustfs/{{ OBJSTORAGE_DISCOVERY_BUCKET_NAME }}
objstorage_set_public_read_only {{ OBJSTORAGE_DISCOVERY_BUCKET_NAME }}
{% endif %}
{% endif %}
