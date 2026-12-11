Object storage for Open edX
===========================================================

This is a plugin for `Tutor <https://docs.tutor.edly.io>`_ that configures Open
edX's object storage. One config key, ``OBJSTORAGE_BACKEND``, picks which of
three backends actually runs:

.. list-table::
   :header-rows: 1

   * - You want
     - Set ``OBJSTORAGE_BACKEND`` to
   * - An S3 server on your own hardware, alongside Open edX (the default)
     - ``rustfs``
   * - Azure Blob Storage — **read the warning below first**
     - ``azure``
   * - AWS S3, GCS, Ceph, DigitalOcean Spaces, or any other S3-compatible
       provider (including a RustFS/MinIO instance on a separate machine)
     - ``external_s3``

This plugin supersedes the previous, separately-released ``tutor-rustfs``
plugin, and its ``rustfs`` backend is the successor to the archived
``tutor-minio`` — see `MIGRATING.rst <MIGRATING.rst>`_ if you're coming from
either of those (``tutor-minio`` is the most common case, and the only one
of the two that's a real data migration rather than a config rename). It is
**not**
affiliated with `tutor-contrib-s3 <https://github.com/cleura/tutor-contrib-s3>`_,
an independently maintained plugin; the ``external_s3`` backend here
reimplements equivalent functionality so this plugin can be a complete,
standalone choice, but that project continues to exist on its own and is not
replaced or depended upon by this one.

.. warning::

   **The ``azure`` backend has a known residual risk for very large,
   adversarially-ordered uploads — read the details before relying on it.**

   This plugin's own live conformance suite reproducibly hangs ``rclone serve
   s3`` when multipart upload parts arrive out of ascending order and exceed
   ``OBJSTORAGE_AZURE_MULTIPART_BUFFER_LIMIT`` (2GiB by default). Root-caused
   and narrowed, not eliminated: ordinary, non-adversarial uploads (including
   boto3's own default multipart behavior) were never actually at much risk,
   and the configured buffer can be raised further for deployments with
   larger course videos — see ``EVALUATION.md`` Finding 1.

   Read `EVALUATION.md <EVALUATION.md>`_ before using this backend for
   anything beyond evaluation.

How it works
------------

Whichever backend you pick, Open edX keeps talking to one plain S3 endpoint —
nothing in Django or Studio changes based on ``OBJSTORAGE_BACKEND``. What sits
behind that endpoint differs entirely by backend:

- ``rustfs`` runs `RustFS <https://github.com/rustfs/rustfs>`_, a native
  S3-compatible storage *engine*, as a container alongside Open edX, with its
  own data volume and web console.
- ``azure`` runs two `rclone <https://rclone.org>`_ ``serve s3`` processes (one
  authenticated, one anonymous-read-only) as a *translation layer* in front of
  an Azure Blob Storage account — see `EVALUATION.md <EVALUATION.md>`_ for why
  two processes and the full architectural reasoning.
- ``external_s3`` runs **no local infrastructure at all**. Open edX's S3
  client is pointed directly at your own externally-managed bucket(s); this
  plugin only renders Django settings, nothing else.

Selecting a backend you aren't using costs nothing: that backend's
compose/Kubernetes resources, Caddy routing, and init-task logic simply don't
render. Enabling more than one object-storage plugin (``tutor-minio``, this
plugin's own predecessor ``tutor-rustfs``, a plugin registered as
``rclonegateway`` (an unpublished fork this plugin's ``azure`` backend
originated from), or ``tutor-contrib-s3``) raises an error, since they'd
collide on the same Open edX settings.

Installation
------------

Until the first release is published on PyPI, install from Git::

    pip install "git+https://github.com/overhangio/tutor-objectstorage"
    tutor plugins enable objectstorage

With no further configuration, this reproduces a zero-account ``rustfs``
deployment — ``tutor local launch`` works immediately, the same experience
``tutor-rustfs`` gave on its own.

Coming from MinIO or local storage?
-----------------------------------

Existing files don't move by themselves. Two commands copy them into the
``rustfs`` backend and check the result, on ``tutor local`` and
``tutor k8s``:

::

    tutor local do objectstorage-migrate --from filesystem|minio [--dry-run] [--verify] [--verify-only]
    tutor local do objectstorage-verify

The copy reads Open edX's media folders or tutor-minio's data directory
directly (no MinIO server needed, except for MinIO's newer ``xl`` data
format, which is read through a running MinIO), is safe to re-run, never
modifies the source, and keeps its memory use flat on large instances.
Follow `MIGRATING.rst <MIGRATING.rst>`_: it starts with a quick start per
path and covers the supported versions, carrying tutor-minio's settings
over, the short-downtime two-pass runbooks, what is deliberately not copied
(and why), large instances, and troubleshooting.

Testing without external accounts
----------------------------------

The ``rustfs`` backend needs no external account by definition. The ``azure``
backend defaults to `Azurite <https://github.com/Azure/Azurite>`_, Microsoft's
own free local Azure Storage emulator, so it can be evaluated without a real
Azure subscription either (besides the risk acknowledgment above). The
``external_s3`` backend has no local-emulator option — it is, by definition,
pointed at a real external account.

Configuration
--------------

Shared across all three backends:

- ``OBJSTORAGE_BACKEND`` (default: ``"rustfs"``) — ``rustfs``, ``azure``, or
  ``external_s3``.
- ``OBJSTORAGE_BUCKET_NAME`` (default: ``"openedx"``) — the one bucket that
  is anonymously readable, on the backends that support that distinction.
  "Readable" means anonymous ``GetObject`` only: the init task applies a
  policy that does **not** grant bucket listing, so object keys (e.g. hashed
  profile-image filenames) cannot be enumerated without credentials.
- ``OBJSTORAGE_FILE_UPLOAD_BUCKET_NAME`` (default: ``"openedxuploads"``)
- ``OBJSTORAGE_VIDEO_UPLOAD_BUCKET_NAME`` (default: ``"openedxvideos"``)
- ``OBJSTORAGE_GRADES_BUCKET_NAME`` (default: ``"openedxgrades"``)
- ``OBJSTORAGE_OPENEDX_LEARNING_BUCKET_NAME`` (default: ``"openedxlearning"``)
- ``OBJSTORAGE_IMPORT_EXPORT_BUCKET_NAME`` (default:
  ``"openedximportexport"``) — **private** bucket for course import/export
  artifacts (the user_tasks export tarball, course-metadata exports) and the
  block-structure cache. These contain whole-course data (unreleased
  content, problem answers, grading policy), so they must never land in the
  public ``OBJSTORAGE_BUCKET_NAME`` bucket; they are served via signed URLs.
- ``OBJSTORAGE_DISCOVERY_BUCKET_NAME`` (default: ``"discoveryuploads"`` when
  the ``discovery`` plugin is enabled, otherwise empty) — also anonymously
  readable (``GetObject`` only, no listing), for the same reason as the main
  bucket.
- ``OBJSTORAGE_LIVEDEPS_BUCKET_NAME`` (default: ``"livedeps"`` when the
  `livedeps <https://github.com/overhangio/tutor-livedeps>`_ plugin is
  enabled, otherwise empty) — **private** bucket for the livedeps package
  archive. It can contain private Python packages, so it must never land in
  the public ``OBJSTORAGE_BUCKET_NAME`` bucket.
- ``OBJSTORAGE_QUERYSTRING_AUTH`` (default: ``true``) — sign file URLs
  (valid for one week), as tutor-minio's ``MINIO_QUERYSTRING_AUTH`` did.
  Profile images are always unsigned. Leave it on: it applies to every
  storage that doesn't set its own value, including the **private** grades
  bucket, whose download links stop working (403) without a signature.
- ``OPENEDX_AWS_ACCESS_KEY`` / ``OPENEDX_AWS_SECRET_ACCESS_KEY`` — Tutor-core
  settings this plugin wires up automatically for ``rustfs``/``azure``
  (generated, random secret); for ``external_s3`` you set these two yourself.

``rustfs`` backend:

- ``OBJSTORAGE_RUSTFS_HOST`` (default: ``"files.{{ LMS_HOST }}"``)
- ``OBJSTORAGE_RUSTFS_CONSOLE_HOST`` (default: ``"rustfs.{{ LMS_HOST }}"``)
- ``OBJSTORAGE_RUSTFS_REGION`` (default: ``"us-east-1"``)
- ``OBJSTORAGE_RUSTFS_DOCKER_IMAGE`` (default:
  ``"docker.io/rustfs/rustfs:1.0.0"``)
- ``OBJSTORAGE_RUSTFS_RC_DOCKER_IMAGE`` (default:
  ``"docker.io/rustfs/rc:v0.1.36"``) — the init/admin client image.
- ``OBJSTORAGE_RUSTFS_UID`` / ``OBJSTORAGE_RUSTFS_GID`` (both default:
  ``10001``)

RustFS runs as a non-root user and stores data on a bind-mounted volume. On a
fresh Linux install, create the data directory with the right owner *before*
the first ``tutor local start``::

    mkdir -p "$(tutor config printroot)/data/rustfs"
    sudo chown -R 10001:10001 "$(tutor config printroot)/data/rustfs"

(Docker Desktop on macOS/Windows maps bind-mount ownership to the host user,
so this only bites on native Linux — i.e. most production hosts. Kubernetes
handles this automatically via ``fsGroup``.)

``azure`` backend:

- ``OBJSTORAGE_AZURE_ACKNOWLEDGE_RISK`` (default: ``false``) — **required**
  to be ``true`` before any Azure infrastructure renders. See the warning
  above and `EVALUATION.md <EVALUATION.md>`_.
- ``OBJSTORAGE_AZURE_HOST`` (default: ``"files.{{ LMS_HOST }}"``)
- ``OBJSTORAGE_AZURE_REGION`` (default: ``"us-east-1"``)
- ``OBJSTORAGE_AZURE_DOCKER_IMAGE`` (default:
  ``"docker.io/rclone/rclone:1.75.1"``) — **hard-pinned to an exact tag.**
  1.75.1 fixes CVE-2026-88045, an unauthenticated memory-exhaustion
  denial-of-service in rclone's multipart upload path — never go below it.
  If you bump this, re-run the live conformance suite against the new tag
  first.
- ``OBJSTORAGE_AZURE_UID`` / ``OBJSTORAGE_AZURE_GID`` (both default: ``1009``)
- ``OBJSTORAGE_AZURE_ACCOUNT`` / ``OBJSTORAGE_AZURE_ACCOUNT_KEY`` /
  ``OBJSTORAGE_AZURE_ENDPOINT`` — default to Azurite's fixed, publicly
  documented, non-secret values. To use a real Azure Storage account, override
  all three together (``OBJSTORAGE_AZURE_ENDPOINT`` e.g.
  ``https://<account>.blob.core.windows.net``).
- ``OBJSTORAGE_AZURE_AZURITE_DOCKER_IMAGE`` (default:
  ``"mcr.microsoft.com/azure-storage/azurite:3.37.0"``)
- ``OBJSTORAGE_AZURE_MULTIPART_BUFFER_LIMIT`` (default: ``"2G"``) — memory
  ``rclonegw`` will buffer, per in-flight multipart upload, for parts that
  arrive before the part it's actually waiting to write next (the S3 API
  allows parts to arrive in any order). Raised past rclone's own 256MiB
  default because a single out-of-order video upload can legitimately
  exceed that; still a bound, not unlimited (rclone accepts ``"0"`` for
  that, not recommended — see `EVALUATION.md <EVALUATION.md>`_ Finding 1).
  If your course videos routinely exceed this, raise it further, at the
  cost of more worst-case memory per concurrent multipart upload.

There is no console setting for this backend: rclone has no web console or
bucket browser. Use the Azure Portal, Azure Storage Explorer, or
``rclone ncdu`` against the same ``azureblob:`` remote instead.

``external_s3`` backend:

- ``OBJSTORAGE_EXTERNAL_S3_ENDPOINT_HOST`` / ``OBJSTORAGE_EXTERNAL_S3_PORT``
  (both default: ``""``) — leave empty for real AWS S3; set both for any
  other S3-compatible provider.
- ``OBJSTORAGE_EXTERNAL_S3_REGION`` (default: ``""``) — required for real AWS
  S3.
- ``OBJSTORAGE_EXTERNAL_S3_USE_SSL`` (default: ``true``)
- ``OBJSTORAGE_EXTERNAL_S3_ADDRESSING_STYLE`` (default: ``"auto"``) — set to
  ``"path"`` for a Ceph RGW endpoint without ``rgw_dns_name`` configured.
- ``OBJSTORAGE_EXTERNAL_S3_CUSTOM_DOMAIN`` (default: ``""``) — do not set this
  for real AWS S3.
- ``OBJSTORAGE_EXTERNAL_S3_PROFILE_IMAGE_BUCKET`` (default:
  ``"{{ OBJSTORAGE_BUCKET_NAME }}"``) — set to ``""`` to keep profile images
  on local filesystem instead of object storage.
- ``OBJSTORAGE_EXTERNAL_S3_PROFILE_IMAGE_CUSTOM_DOMAIN`` (default: ``""``)

**This backend provisions no buckets automatically** — different providers
have genuinely different ACL/CLI semantics, so, matching how
``tutor-contrib-s3`` already works, you create and access-control every
bucket listed above yourself before enabling this plugin. ``tutor local do
init`` will print exactly which bucket names it expects.

**Access control is your responsibility, and the public buckets need
read-but-not-list.** Only ``OBJSTORAGE_BUCKET_NAME`` (and
``OBJSTORAGE_DISCOVERY_BUCKET_NAME`` when discovery is enabled) should allow
anonymous reads, and only of *objects* — never bucket listing, which would
let anyone enumerate every key (hashed profile-image filenames, and anything
else stored there). Grant ``s3:GetObject`` to ``*`` and nothing more; do
**not** grant ``s3:ListBucket``. On Google Cloud Storage that means
``roles/storage.legacyObjectReader`` for ``allUsers`` — **not**
``roles/storage.objectViewer``, which also allows listing. Every other
bucket, including ``OBJSTORAGE_IMPORT_EXPORT_BUCKET_NAME``, must be fully
private (served only via signed URLs). The ``rustfs`` and ``azure`` backends
apply exactly this split automatically; this backend cannot, because it does
not control your provider.

**Google Cloud Storage: course import/export is handled for you.** GCS
applies *decompressive transcoding* to any object stored with
``Content-Encoding: gzip`` — it serves the object decompressed and without a
``Content-Length`` header, which breaks boto3's download (course import
failing at "Unpacking" with ``KeyError: 'ContentLength'``, and exports
arriving as a plain tar). This plugin stores import/export archives without
``Content-Encoding`` precisely so this doesn't happen; no GCS-side setting is
needed.

**CORS is also your responsibility, specifically.** This backend has no
Caddy vhost of its own — the browser downloads a grade report, a course
export, or any other private-bucket object directly from your provider,
not through anything this plugin runs. If a JS-driven cross-origin
download (not a plain link click, which isn't subject to CORS) fails in
the browser console with something like "No 'Access-Control-Allow-Origin'
header is present" or "Response to preflight request doesn't pass access
control check", that is your bucket's own CORS configuration, not a bug
in this plugin — set a CORS policy on every bucket listed above via your
provider's own tooling (e.g. ``aws s3api put-bucket-cors`` for real AWS
S3) that allows your Open edX host(s) as an origin. The ``rustfs`` and
``azure`` backends both set this up for you automatically, because this
plugin controls their infrastructure; it cannot do the same here.

List each site **explicitly** (LMS, Studio and the MFE host, with their
scheme), not ``"*"``: the Instructor Dashboard downloads reports with
credentials, and browsers reject a wildcard origin for that ("Failed to
download report."). For AWS S3, for example::

    {"CORSRules": [{
        "AllowedOrigins": ["https://lms.example.com", "https://studio.lms.example.com",
                           "https://apps.lms.example.com"],
        "AllowedMethods": ["GET", "HEAD"],
        "AllowedHeaders": ["*"],
        "ExposeHeaders": ["ETag", "Content-Range", "Accept-Ranges"],
        "MaxAgeSeconds": 3600}]}

S3 answers a listed origin with that origin and
``Access-Control-Allow-Credentials: true``, which is what the browser
needs.

DNS records
-----------

Whichever of ``OBJSTORAGE_RUSTFS_HOST``, ``OBJSTORAGE_RUSTFS_CONSOLE_HOST``, or
``OBJSTORAGE_AZURE_HOST`` applies to your chosen backend must resolve to your
server. ``external_s3`` has no such requirement — it talks to your provider's
own endpoint.

Kubernetes
----------

Both the ``rustfs`` and ``azure`` backends ship full Kubernetes parity
(``tutor k8s ...``). The ``azure`` backend additionally ships a
``NetworkPolicy`` restricting both its gateway Deployments to ingress from the
Caddy pod only — this is not optional hardening; see `EVALUATION.md
<EVALUATION.md>`_. The ``external_s3`` backend creates no Kubernetes resources
at all.

With ``rustfs``, the credentials live in one Secret,
``objectstorage-credentials-<hash>``, generated by Kustomize and read
through ``secretKeyRef`` by the rustfs Deployment and every objectstorage
Job, so the secret never appears in a Pod spec or a Job's command line.
Because the name carries a hash of the content, changing the credentials
rolls the rustfs pod, like the LMS's settings ConfigMaps. ``tutor k8s
start rustfs`` applies it, and the plugin applies it before every ``tutor
k8s do`` job, so ``tutor k8s do init`` works before a full start too. The ``rustfs`` PersistentVolumeClaim uses the cluster's
default StorageClass; see `MIGRATING.rst <MIGRATING.rst>`_ ("Before you
start") to choose another one.

Testing
-------

See `TESTING.rst <TESTING.rst>`_ for the full tiered procedure, and
`EVALUATION.md <EVALUATION.md>`_ for the ``azure`` backend's live-testing
results and what they mean for whether it's a good idea for your deployment.

::

    pip install -e ".[dev]"
    make test

License
-------

This work is licensed under the terms of the `GNU Affero General Public License
(AGPL) <https://www.gnu.org/licenses/agpl-3.0.en.html>`_.

Maintained by
--------------

This Tutor plugin is maintained by Umair Naveed from
`Edly <https://edly.io>`__. Community support is available from the official
`Open edX forum <https://discuss.openedx.org>`__. Do you need help with this
plugin? See the `troubleshooting
<https://docs.tutor.edly.io/troubleshooting.html>`__ section from the Tutor
documentation.
