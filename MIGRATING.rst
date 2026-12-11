Migrating to tutor-objectstorage
=================================

Which section applies?

.. list-table::
   :header-rows: 1

   * - You run today
     - Data to move?
     - Section
   * - Open edX with **no storage plugin** (files on the local disk)
     - Yes
     - `From local filesystem storage`_
   * - **tutor-minio**
     - Yes
     - `From tutor-minio`_
   * - **tutor-rustfs** (this plugin's predecessor)
     - No: same volume, config rename only
     - `From tutor-rustfs`_
   * - **tutor-contrib-s3**, or MinIO in gateway mode
     - No: objects already live in the external account
     - `From tutor-contrib-s3 (optional)`_

The data migrations use two commands this plugin adds:

- ``tutor local|k8s do objectstorage-migrate --from filesystem|minio``
  copies existing files into the ``rustfs`` backend. It runs a pre-flight
  check first and stops with the exact fix if something is off. It is safe
  to re-run **until the switch**: only new or changed files are copied, and
  the source is never modified. After the switch, a copy run would bring
  back files Open edX deleted since (a removed profile image, say), so
  from then on only use ``--verify-only``. Options: ``--dry-run`` (plan
  only, changes nothing), ``--verify-only`` (compare by MD5 without
  copying anything; objects missing from rustfs are reported, never copied
  back), ``--verify`` (copy, then compare every object by MD5; slow; it also
  catches a source edited after the copy whose mtime didn't move forward,
  which the normal size/time comparison can't see; objects Open edX
  rewrote after the copy, such as a new profile image, are listed as
  ``NOTE ... changed by Open edX after the copy`` and don't fail it),
  ``--only media,ora2,...`` (filesystem sources), ``--workers N`` and
  ``--verbose``.
- ``tutor local|k8s do objectstorage-verify`` runs after the switch, with
  Open edX's real settings, and checks that files the database refers to
  can be found (profile images, video images and transcripts, certificate
  assets, ORA2 attachments, course exports...).

The copy runs inside the Open edX image you already have, reads the source
directly (no MinIO server is needed, except for the newer ``xl`` data
format), and talks to rustfs over the internal network. Only the ``rustfs`` backend is a supported destination.

Quick start
-----------

The short version of each path. Read the linked section before you run it
on a real site: it explains every step and what can go wrong.

**Local disk → rustfs** (`From local filesystem storage`_)

1. Back up, then with the site up: ``tutor plugins enable objectstorage &&
   tutor config save``.
2. ``tutor local dc up -d rustfs`` and ``tutor local dc up -d
   --force-recreate caddy``.
3. ``tutor local do objectstorage-migrate --from filesystem --dry-run``,
   then the same without ``--dry-run`` (site still live).
4. Stop ``lms cms lms-worker cms-worker``, run the migration again (only
   what changed), then ``tutor local start -d``.
5. ``tutor local do objectstorage-verify``.

**tutor-minio → rustfs** (`From tutor-minio`_)

1. Back up, capture your MinIO settings (step A), swap the plugins, apply
   them (step B).
2. ``tutor local dc up -d rustfs``; dry run, then pass 1 with ``--from
   minio`` (site still live).
3. Stop the writers and the minio container, pass 2, ``tutor local start
   -d``, then ``tutor local dc up -d --force-recreate caddy``.
4. ``tutor local do objectstorage-verify``.

On Kubernetes, and for a MinIO data directory in the newer ``xl`` format,
follow the full sections below.

.. contents::
   :local:
   :depth: 2

Supported versions
------------------

The migration supports the Tutor releases this plugin supports (Tutor 20
to 23), and the tutor-minio releases that exist for them:

.. list-table::
   :header-rows: 1

   * - You run
     - Status
   * - Tutor 20–23, no storage plugin
     - Supported: `From local filesystem storage`_
   * - Tutor 20–22 with tutor-minio v20–v22
     - Supported: `From tutor-minio`_
   * - An older Tutor or tutor-minio
     - Upgrade first, then migrate (below)
   * - ``MINIO_DOCKER_IMAGE`` overridden to a MinIO from late 2022 or later
     - Supported through a running MinIO: `Newer MinIO data format (xl)`_

.. warning::

   **tutor-minio users: migrate before upgrading to Tutor 23 (Willow).**
   tutor-minio is removed in Willow and can't be installed there, so run the
   migration on Tutor 22 or earlier.

Every tutor-minio release since v14 runs a MinIO server from before
October 2022, which stores objects as plain files ("FS mode"). That is why
the migration can read MinIO's data directory without running MinIO, and
why it needs no per-version handling.

**Older installs: upgrade first.** Upgrade Tutor and tutor-minio one release
at a time, as Open edX already requires, **keeping MinIO enabled**. Run
``tutor local launch`` (or ``tutor k8s launch``) once on the target release,
which creates any new buckets, then follow this guide.

.. warning::

   **Do not change MINIO_DOCKER_IMAGE** to "upgrade MinIO" on the way. A
   MinIO server from late 2022 or later refuses the existing data
   (``found backend type fs, expected xl or xl-single``) and your install
   stops working. The version that matters here is Tutor's and
   tutor-minio's, not MinIO's.

Before you start
----------------

- **Back up** the data directories (or PVCs) and the databases.
- **Install** the plugin. Until the first release is on PyPI::

      pip install "git+https://github.com/overhangio/tutor-objectstorage"

- **DNS and TLS.** After the switch, every media URL points at
  ``files.<LMS_HOST>`` (``OBJSTORAGE_RUSTFS_HOST``), and the RustFS console
  at ``rustfs.<LMS_HOST>``. Both names must resolve before you switch:
  Caddy fetches their certificates when it starts. Filesystem users have
  never needed this host before.
- **Linux hosts (local):** create the rustfs data directory with the right
  owner::

      mkdir -p "$(tutor config printroot)/data/rustfs"
      sudo chown -R 10001:10001 "$(tutor config printroot)/data/rustfs"

- **Kubernetes: rustfs storage.** The ``rustfs`` PersistentVolumeClaim sets
  no ``storageClassName``, so it uses the cluster's default StorageClass,
  like Tutor's own volumes (MySQL, MongoDB...). If the cluster has no
  default, or rustfs should use another class, set it with a
  ``k8s-override`` patch in a small Tutor plugin **before** the first
  ``tutor k8s start`` (a bound claim's class can't be changed)::

      apiVersion: v1
      kind: PersistentVolumeClaim
      metadata:
        name: rustfs
      spec:
        storageClassName: <your-class>

  rustfs runs as uid/gid 10001 and relies on ``fsGroup: 10001`` to own its
  data directory. Volume types that ignore ``fsGroup`` (``hostPath``, some
  NFS setups) need that directory owned by 10001 beforehand.
- **Writers to stop** during the short downtime: ``lms cms lms-worker
  cms-worker``, plus ``discovery`` and ``xqueue`` if you use them. Let
  pending xqueue submissions finish grading first: xqueue's files are not
  migrated (they are only needed while a submission is being graded).
- **Output.** The migration prints its report to the terminal. Keep it:
  pipe each run through ``| tee <file>`` locally. On Kubernetes, ``tutor k8s
  do`` doesn't show job output; the command prints the ``kubectl logs``
  line to follow it from another terminal (finished jobs are deleted after
  an hour).

From local filesystem storage
-----------------------------

Files are read from these host paths (local) and copied to these buckets.
Each path can be changed with its config key (absolute, or relative to the
Tutor root):

.. list-table::
   :header-rows: 1

   * - Source
     - Default path (``tutor local``)
     - Config key
   * - media (``MEDIA_ROOT``)
     - ``data/openedx-media``
     - ``OBJSTORAGE_MIGRATE_MEDIA_PATH``
   * - private media (openedx-learning)
     - ``data/openedx-media-private``
     - ``OBJSTORAGE_MIGRATE_MEDIA_PRIVATE_PATH``
   * - ORA2 attachments
     - ``data/lms/ora2``
     - ``OBJSTORAGE_MIGRATE_ORA2_PATH``
   * - discovery media (only with discovery)
     - ``data/discovery/media``
     - ``OBJSTORAGE_MIGRATE_DISCOVERY_MEDIA_PATH``

Local (two passes, short downtime)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Start with the site fully up (the LMS and CMS answer requests). A
``config save`` while they are still booting can leave them crashing on
half-written settings.

::

    tutor plugins enable objectstorage
    tutor config save          # persists the new secret; add --set OBJSTORAGE_MIGRATE_*_PATH=... if needed
    tutor local dc up -d rustfs        # NOT `tutor local start`: the running LMS keeps serving from disk
    tutor local dc up -d --force-recreate caddy   # loads the files.<host> site and its network alias now

    tutor local do objectstorage-migrate --from filesystem --dry-run | tee migrate-dry-run.log
    tutor local do objectstorage-migrate --from filesystem | tee migrate-pass1.log   # site still live

    tutor local stop lms cms lms-worker cms-worker     # + discovery xqueue; downtime starts
    tutor local do objectstorage-migrate --from filesystem | tee migrate-pass2.log   # only what changed
    tutor local start -d                               # now on object storage; downtime ends

    tutor local do objectstorage-verify
    tutor local do livedeps                            # only if you use tutor-livedeps (see below)
    tutor local do objectstorage-migrate --from filesystem --verify-only    # optional full checksum, site up; copies nothing

Keep ``data/openedx-media*`` and ``data/lms/ora2`` until you are satisfied;
the migration never deletes them.

If an LMS or CMS container restarts between ``config save`` and the switch,
it switches to object storage early. That works because Caddy was recreated
up front (a plain ``restart`` reloads the Caddyfile but doesn't add the
``files.<host>`` network alias the LMS uses to reach rustfs). Its new
uploads go to rustfs, pass 2 copies the older files, and an object already
in rustfs that is newer than the source is never overwritten.

Kubernetes
~~~~~~~~~~

Stock Tutor k8s keeps media inside the pods (it is lost on restart), so
there is usually nothing to migrate. If you mounted your own PVCs, point the
migration at them as ``<pvc>[:<subPath>]``::

    tutor config save \
        --set OBJSTORAGE_MIGRATE_K8S_MEDIA_VOLUME=openedx-media \
        --set OBJSTORAGE_MIGRATE_K8S_ORA2_VOLUME=openedx-media:ora2
    tutor k8s start rustfs
    tutor k8s do objectstorage-migrate --from filesystem --dry-run

Then follow the same shape as `Kubernetes (tutor-minio)`_ below. A live
first pass needs ``ReadWriteMany`` volumes; with ``ReadWriteOnce``, scale
LMS/CMS to 0 first and do a single pass.

From tutor-minio
----------------

1. Carry your MinIO settings over
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Bucket names, the secret and a customised host must stay the same, so
existing URLs and stored references keep working. Do this in two steps.

**Step A: capture**, while the minio plugin is still enabled::

    umask 077
    CFG="$(tutor config printroot)/config.yml"
    {
      for k in BUCKET_NAME FILE_UPLOAD_BUCKET_NAME VIDEO_UPLOAD_BUCKET_NAME GRADES_BUCKET_NAME \
               OPENEDX_LEARNING_BUCKET_NAME QUERYSTRING_AUTH AWS_SECRET_ACCESS_KEY; do
        echo "MINIO_$k=$(tutor config printvalue MINIO_$k)"
      done
      # templated defaults: carry over only when customised
      for k in HOST DISCOVERY_BUCKET_NAME; do
        grep -q "^MINIO_$k:" "$CFG" && echo "MINIO_$k=$(tutor config printvalue MINIO_$k)"
      done
    } > minio-values.env     # contains the secret: keep it private, delete it afterwards

**Swap the plugins**::

    tutor plugins disable minio      # the minio container/pod keeps running for now
    tutor plugins enable objectstorage

**Step B: apply**, in ONE full save (not ``--env-only``), with the site
fully up (not while the LMS or CMS is still starting)::

    . ./minio-values.env
    tutor config save \
      --set OBJSTORAGE_BUCKET_NAME="$MINIO_BUCKET_NAME" \
      --set OBJSTORAGE_FILE_UPLOAD_BUCKET_NAME="$MINIO_FILE_UPLOAD_BUCKET_NAME" \
      --set OBJSTORAGE_VIDEO_UPLOAD_BUCKET_NAME="$MINIO_VIDEO_UPLOAD_BUCKET_NAME" \
      --set OBJSTORAGE_GRADES_BUCKET_NAME="$MINIO_GRADES_BUCKET_NAME" \
      --set OBJSTORAGE_OPENEDX_LEARNING_BUCKET_NAME="$MINIO_OPENEDX_LEARNING_BUCKET_NAME" \
      --set OBJSTORAGE_QUERYSTRING_AUTH="$MINIO_QUERYSTRING_AUTH" \
      --set OBJSTORAGE_AWS_SECRET_ACCESS_KEY="$MINIO_AWS_SECRET_ACCESS_KEY" \
      --set OPENEDX_AWS_SECRET_ACCESS_KEY="$MINIO_AWS_SECRET_ACCESS_KEY" \
      ${MINIO_HOST:+--set OBJSTORAGE_RUSTFS_HOST="$MINIO_HOST"} \
      ${MINIO_DISCOVERY_BUCKET_NAME:+--set OBJSTORAGE_DISCOVERY_BUCKET_NAME="$MINIO_DISCOVERY_BUCKET_NAME"}

Set **both** secret keys. ``tutor config save --set`` renders
``OPENEDX_AWS_SECRET_ACCESS_KEY`` (which normally follows
``OBJSTORAGE_AWS_SECRET_ACCESS_KEY``) *before* applying your ``--set``
values, so setting only one leaves the other at a different value. The
migration's pre-flight refuses to run in that case, and also when step B was
skipped, when the environment wasn't re-rendered, or when a customised
``MINIO_*_BUCKET_NAME`` wasn't carried over; each error names the fix.

.. list-table:: What carries over
   :header-rows: 1

   * - tutor-minio
     - tutor-objectstorage
     - tutor-minio default
   * - ``MINIO_BUCKET_NAME``
     - ``OBJSTORAGE_BUCKET_NAME``
     - ``openedx``
   * - ``MINIO_FILE_UPLOAD_BUCKET_NAME``
     - ``OBJSTORAGE_FILE_UPLOAD_BUCKET_NAME``
     - ``openedxuploads``
   * - ``MINIO_VIDEO_UPLOAD_BUCKET_NAME``
     - ``OBJSTORAGE_VIDEO_UPLOAD_BUCKET_NAME``
     - ``openedxvideos``
   * - ``MINIO_GRADES_BUCKET_NAME``
     - ``OBJSTORAGE_GRADES_BUCKET_NAME``
     - ``openedxgrades``
   * - ``MINIO_OPENEDX_LEARNING_BUCKET_NAME``
     - ``OBJSTORAGE_OPENEDX_LEARNING_BUCKET_NAME``
     - ``openedxlearning``
   * - ``MINIO_QUERYSTRING_AUTH``
     - ``OBJSTORAGE_QUERYSTRING_AUTH``
     - ``true``
   * - ``MINIO_HOST`` (if customised)
     - ``OBJSTORAGE_RUSTFS_HOST``
     - ``files.{{ LMS_HOST }}``
   * - ``MINIO_DISCOVERY_BUCKET_NAME`` (if customised)
     - ``OBJSTORAGE_DISCOVERY_BUCKET_NAME``
     - ``discoveryuploads`` with discovery
   * - ``MINIO_AWS_SECRET_ACCESS_KEY``
     - ``OBJSTORAGE_AWS_SECRET_ACCESS_KEY`` **and** ``OPENEDX_AWS_SECRET_ACCESS_KEY``
     - generated

The old ``MINIO_*`` keys stay in ``config.yml``, which keeps a rollback
simple. ``MINIO_CONSOLE_HOST`` is not carried over: the console moves to
``rustfs.<LMS_HOST>``.

2. Copy, locally
~~~~~~~~~~~~~~~~

The migration reads ``data/minio`` directly
(``OBJSTORAGE_MIGRATE_MINIO_DATA_PATH``)::

    tutor local dc up -d rustfs        # no --remove-orphans: minio stays up and the LMS keeps using it
    tutor local do objectstorage-migrate --from minio --dry-run | tee migrate-dry-run.log
    tutor local do objectstorage-migrate --from minio | tee migrate-pass1.log    # site still live

    tutor local stop lms cms lms-worker cms-worker     # + discovery xqueue; downtime starts
    docker stop "$(tutor config printvalue LOCAL_PROJECT_NAME)-minio-1"    # freeze the source
    tutor local do objectstorage-migrate --from minio | tee migrate-pass2.log
    tutor local start -d               # also removes the orphaned minio container
    tutor local dc up -d --force-recreate caddy   # REQUIRED: see below

    tutor local do objectstorage-verify
    tutor local do livedeps            # only if you use tutor-livedeps

.. warning::

   **Recreate Caddy after** ``tutor local start -d``. Caddy's configuration
   file is mounted from disk and ``start`` doesn't reload it, so until it
   is recreated ``files.<host>`` still points at the MinIO container that
   ``start`` just removed, and every media request fails.
   (``tutor local launch`` works because it stops everything first.)

Caddy is deliberately *not* restarted before the switch: until then,
``files.<host>`` still points at MinIO, which the running LMS uses. An LMS
that restarts early keeps writing to MinIO through it (same secret and
bucket names), and pass 2 copies those writes.

Keep ``data/minio`` until you are satisfied.

.. _Kubernetes (tutor-minio):

3. Copy, on Kubernetes
~~~~~~~~~~~~~~~~~~~~~~

On k8s the migration reads through the old ``minio`` Service, which keeps
running after ``plugins disable`` (Tutor never deletes resources). That
gives a live first pass and avoids mounting MinIO's ``ReadWriteOnce`` PVC
while the minio pod still holds it. Include the endpoint in step B's save::

    --set OBJSTORAGE_MIGRATE_MINIO_ENDPOINT=http://minio:9000

Then::

    tutor k8s start rustfs                 # first: the copy needs rustfs. The LMS keeps its old config
    tutor k8s do objectstorage-migrate --from minio --dry-run
    tutor k8s do objectstorage-migrate --from minio        # pass 1, site live
    #   follow the output in another terminal with the `kubectl logs` line the command prints

    kubectl -n <ns> get deploy lms cms lms-worker cms-worker \
        -o custom-columns=NAME:.metadata.name,REPLICAS:.spec.replicas     # RECORD these
    kubectl -n <ns> scale deploy lms cms lms-worker cms-worker --replicas=0   # downtime starts
    tutor k8s do objectstorage-migrate --from minio        # pass 2
    kubectl -n <ns> delete deploy minio                    # only now. KEEP the minio PVC
    tutor k8s start                                        # new config; Caddy restarts by itself
    tutor k8s scale lms <N>; tutor k8s scale cms <N>       # ...restore every recorded count
    tutor k8s do objectstorage-verify
    tutor k8s do livedeps                                  # only if you use tutor-livedeps

``tutor k8s start`` does **not** restore the replica counts (Tutor's
Deployments don't set ``replicas``), hence the record/restore steps.
Delete the ``minio`` Service and PVC once you are satisfied.

**If the minio pod can't run.** tutor-minio v20–v22 pin
``docker.io/minio/minio`` images that are no longer downloadable, so a
minio pod rescheduled onto a node without the cached image ends in
``ImagePullBackOff``. Migrate soon, and don't drain nodes first. If it
happens: scale the writers to 0, ``kubectl delete deploy minio``, unset the
endpoint (``tutor config save --set OBJSTORAGE_MIGRATE_MINIO_ENDPOINT=``)
and run one pass reading the PVC directly
(``OBJSTORAGE_MIGRATE_K8S_MINIO_VOLUME``, default ``minio``). Never start
that while a pod still mounts the PVC: the job would wait forever.

Newer MinIO data format (xl)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

**Who this is for.** No tutor-minio release writes this format: v20–v22 all
run MinIO ``RELEASE.2022-03-26``, which stores plain files ("FS mode").
You have ``xl`` data only if ``MINIO_DOCKER_IMAGE`` was overridden with a
MinIO from late 2022 or later. ``.minio.sys/format.json`` then says
``"format":"xl-single"`` (or ``"xl"``) and every object is a directory
with an ``xl.meta`` file.

**What the migration does.** It checks the format before reading anything.
For ``xl`` data read from disk it stops with exit code 2 and copies
nothing, because ``xl`` objects can't be read as plain files (they may be
split, erasure-coded or compressed).

**How to migrate it: read through the MinIO server.** The server that
wrote the data can still serve it, so the migration reads it over the S3
API instead (the "endpoint reader"). This is tested against
``RELEASE.2023-07-07`` ``xl-single`` data. Same steps as `2. Copy,
locally`_, with these differences:

1. In step B, add the endpoint (and the secret, if your MinIO's root
   password is not ``MINIO_AWS_SECRET_ACCESS_KEY``)::

       --set OBJSTORAGE_MIGRATE_MINIO_ENDPOINT=http://minio:9000
       # --set OBJSTORAGE_MIGRATE_MINIO_SECRET_KEY=<root password>

   The minio container keeps running after ``plugins disable minio``, so
   ``http://minio:9000`` stays reachable from the migration job.

2. Run the dry run and pass 1 as usual. The report starts with
   ``reading from minio: server at http://minio:9000 (S3 API)``.

3. For pass 2, stop the writers but **keep the minio container running**:
   it is now the source. Skip the ``docker stop ...-minio-1`` line. Then
   ``tutor local start -d`` (which removes the minio container) and recreate
   Caddy, as usual.

**If the minio container is already gone,** start a temporary one on the
same data, with **the same image that wrote it** (never two servers on one
directory; back the data up first, because MinIO writes to
``.minio.sys``)::

    docker run -d --name migrate-minio \
        --network "$(tutor config printvalue LOCAL_PROJECT_NAME)_default" \
        -e MINIO_ROOT_USER="$(tutor config printvalue OPENEDX_AWS_ACCESS_KEY)" \
        -e MINIO_ROOT_PASSWORD="$(tutor config printvalue MINIO_AWS_SECRET_ACCESS_KEY)" \
        -v "$(tutor config printroot)/data/minio:/data" \
        <your MINIO_DOCKER_IMAGE> server /data
    tutor config save --set OBJSTORAGE_MIGRATE_MINIO_ENDPOINT=http://migrate-minio:9000
    # ... migrate, then:
    docker rm -f migrate-minio
    tutor config save --set OBJSTORAGE_MIGRATE_MINIO_ENDPOINT=

On Kubernetes, the endpoint route is the default anyway (`3. Copy, on
Kubernetes`_).

**Limitations.**

- A MinIO server must be running for every pass, including pass 2.
- Reading over the network is slower than reading files, and listing a
  large bucket takes longer.
- Objects come out exactly as the server returns them. Server-side
  encrypted (SSE) objects need the keys the server uses; versioned buckets
  give only the latest version of each object.
- ``--verify`` reads every object back through the server, so it takes
  about as long as the copy.
- The alternative, copying by hand with ``rclone`` or ``mc mirror``, is
  not recommended: you would also have to move ``user_tasks/`` and
  ``course_metadata_export/`` into the private import/export bucket and
  leave out what `What is not copied`_ lists.

Other MinIO buckets
~~~~~~~~~~~~~~~~~~~

A MinIO bucket that matches none of the configured bucket names (for
example one you created by hand) is not skipped: it is copied as is into
a **private** rustfs bucket of the same name, created on the fly. Open edX
doesn't use it. The report says so for each such bucket. If the bucket was
an Open edX bucket you renamed, carry its name over in step B instead. To
leave one out::

    tutor config save --set 'OBJSTORAGE_MIGRATE_EXTRA_RULES=[
      {source: minio, src_bucket: <name>, match: "**", action: skip}]'

What is not copied
------------------

These stay on the source and are listed in the report:

- the block-structure cache (``block-v1:...``, ``i4x:...``): rebuilt on demand;
- temporary import uploads (``olx_import/``, ``library_restore/``);
- the tutor-livedeps archive (``livedeps/``): it can contain private
  packages; rebuild it with ``tutor local|k8s do livedeps`` after the switch;
- user retirement CSVs (``bulk_user_retirement_files/``) and top-level CSV
  uploads (cohort, bulk-unenroll, enrollment-change and account-recovery
  files): personal data that was only needed once;
- clipboard staging files (``staged-content-temp/``): temporary;
- private media other than openedx-learning, and stray files in the ORA2
  tree;
- xqueue submission files (see `Before you start`_).

Course exports (``user_tasks/``, ``course_metadata_export/``) go to the
**private** import/export bucket, also when tutor-minio had them in the
public one.

**The video upload bucket is usually empty.** Studio's video upload
pipeline (``ENABLE_VIDEO_UPLOAD_PIPELINE``, edX's VEM/VEDA service) creates
its S3 client without an endpoint, so it always talks to AWS S3. Neither
tutor-minio nor this plugin can point it at MinIO or rustfs. The bucket
(``OBJSTORAGE_VIDEO_UPLOAD_BUCKET_NAME``) exists for compatibility, and
anything you put in it yourself is copied as is. Course videos themselves
are external URLs (YouTube, a CDN); only their transcripts and thumbnails
are stored, and those are migrated.

**Flagged:** edx-sga submissions (``<org>/<course>/edx_sga/...``) are
still read through Open edX's default storage, so they stay in the public
bucket, as they were with tutor-minio (anonymous read needs the exact key;
listing is not allowed). The report flags them. ``--dry-run`` also lists
every top-level directory that ends up in the public bucket: review it for
anything that shouldn't be public.

Customising the rules
---------------------

The copy rules (first match wins) mirror where this plugin's settings read
each file. For a customised setup, prepend your own with
``OBJSTORAGE_MIGRATE_EXTRA_RULES`` (a YAML list), e.g. to send
``reports/`` to the grades bucket and skip ``tmp/``::

    tutor config save --set 'OBJSTORAGE_MIGRATE_EXTRA_RULES=[
      {source: media, match: "reports/**", action: copy, bucket: GRADES, prefix: "openedx/media/"},
      {source: media, match: "tmp/**", action: skip, reason: "scratch files"}]'

Fields: ``source`` (``media``, ``media-private``, ``ora2``, ``discovery`` or
``minio``), ``match`` (globs; ``**`` spans directories, ``*`` doesn't),
``action`` (``copy``/``skip``), ``bucket`` (``BUCKET``, ``FILE_UPLOAD``,
``VIDEO_UPLOAD``, ``GRADES``, ``OPENEDX_LEARNING``, ``IMPORT_EXPORT``,
``DISCOVERY``, ``LIVEDEPS``, or ``=`` for "same bucket" with ``minio``),
optional ``src_bucket`` (``minio`` only), ``strip``/``prefix`` (key rewrite),
``reason``, ``warn``. The pre-flight validates them.

Other ``OBJSTORAGE_MIGRATE_*`` keys: ``RUN_AS_ROOT`` (run the job as uid 0
if the source files aren't readable by the ``app`` user),
``K8S_MEDIA_VOLUME``, ``K8S_MEDIA_PRIVATE_VOLUME``, ``K8S_ORA2_VOLUME``,
``K8S_DISCOVERY_MEDIA_VOLUME``, ``K8S_MINIO_VOLUME`` (``<pvc>[:<subPath>]``).

Large instances
---------------

- **Memory stays flat.** The copy streams: it never holds the list of
  files in memory. The destination listing it compares against goes to a
  temporary SQLite file inside the job container (about 150 MB of disk per
  million objects), deleted when the job ends. Per-object report lines are
  capped at 500 per kind; the counts are always exact.
- **Speed.** Only listings are compared (size and modification time), so
  a re-run over unchanged files costs a directory walk plus a bucket
  listing, not a re-read. Raise ``--workers`` (default 8) if rustfs and the
  disk can take it; files over 8 MB are uploaded in parts.
- **Downtime.** Run pass 1 as early as you like, even days ahead, and
  again just before the switch: pass 2 then only copies what changed.

Troubleshooting
---------------

- **AccessDenied / SignatureDoesNotMatch** after the switch: the
  environment still has an old secret. Run ``tutor config save`` (full, not
  ``--env-only``) and restart. The migration's pre-flight catches this
  before copying.
- **Media 404s or 502s right after the switch (local), or the LMS can't
  reach** ``files.<host>`` **("connection refused"):** Caddy wasn't
  recreated (``tutor local dc up -d --force-recreate caddy``).
- **The LMS or CMS crash-loops right after** ``tutor config save``: the
  save ran while they were still starting. Run ``tutor local start -d``
  again once the save has finished.
- **"RETRY ... source changed during copy" lines** (exit code 1): the file
  changed while it was being copied, so that copy was dropped. Stop the
  writers (or wait) and run the migration again; only those files are
  copied.
- **"NOTE ... changed by Open edX after the copy"** from ``--verify``: the
  object in rustfs was rewritten by Open edX after the switch (e.g. a new
  profile image). Expected; it isn't compared.
- **Missing profile images or other files** reported by
  ``do objectstorage-verify``: a customised setting stores them somewhere
  the default rules don't expect. Add an ``EXTRA_RULES`` entry for exactly
  those paths and re-run the migration **with only that rule in effect**
  (or with ``--only``): after the switch, an unrestricted copy run also
  brings back every file Open edX deleted since.
- **"MISSING ..." lines from** ``--verify-only``: the object isn't in
  rustfs. After the switch that is normal for files Open edX deleted;
  ``do objectstorage-verify`` checks the files the database still refers
  to. Don't re-run the copy to fill them in.
- **"destination newer, differs" lines:** an object was uploaded to rustfs
  after the switch and is newer than the source copy. It is kept on purpose.
- **A job waits forever on k8s / Multi-Attach error:** a pod still mounts a
  ``ReadWriteOnce`` source PVC. Use the endpoint reader, or scale the
  owning Deployment to 0 first.
- **Replicas not restored on k8s:** see the record/restore steps above.
- **Stopping a run:** Ctrl-C, closing the terminal, or ``kill`` of the
  ``tutor`` process stops and removes the copy job too (``tutor
  local``/``dev``). Only ``kill -9`` can't be caught: then clean up with
  ``docker rm -f $(docker ps -aq --filter name=objectstorage-migrate)``. On
  k8s, stopping ``tutor`` doesn't stop the Job: run ``kubectl delete job
  <name>`` (finished Jobs are deleted after an hour, and a failed one is
  retried once). Don't start a second run while one is going.
- **Objects you didn't migrate appear after the switch:** Open edX writes
  some files itself once it runs on object storage, e.g. its block-structure
  cache (keys starting with ``block-v1:``) in the private import/export
  bucket. They are expected and are not copied from the source.
- **Interrupted run:** just run it again; finished files are skipped.

Rollback
--------

The source is never modified. To go back: re-enable the old plugin
(``tutor plugins disable objectstorage && tutor plugins enable minio``, or
just disable objectstorage for filesystem storage), ``tutor config save``,
then ``tutor local launch`` (or ``tutor k8s start`` and restore replicas).
Files uploaded after the switch exist only in rustfs.

From tutor-rustfs
-----------------

Its service names, bind-mount path and PVC name are kept **identical** in
this plugin, so this is a config-key rename, not a data migration. Tutor has
no mechanism for renaming a plugin's config keys, so it is a manual step::

    # 1. Capture the old plugin's values first.
    tutor config printvalue RUSTFS_BUCKET_NAME
    tutor config printvalue RUSTFS_FILE_UPLOAD_BUCKET_NAME
    tutor config printvalue RUSTFS_VIDEO_UPLOAD_BUCKET_NAME
    tutor config printvalue RUSTFS_GRADES_BUCKET_NAME
    tutor config printvalue RUSTFS_OPENEDX_LEARNING_BUCKET_NAME
    tutor config printvalue RUSTFS_QUERYSTRING_AUTH
    tutor config printvalue RUSTFS_HOST
    tutor config printvalue RUSTFS_CONSOLE_HOST
    tutor config printvalue RUSTFS_REGION
    tutor config printvalue RUSTFS_DOCKER_IMAGE
    tutor config printvalue RUSTFS_RC_DOCKER_IMAGE
    tutor config printvalue RUSTFS_UID
    tutor config printvalue RUSTFS_GID
    tutor config printvalue RUSTFS_AWS_SECRET_ACCESS_KEY

    # 2. Swap the plugin.
    pip install "git+https://github.com/overhangio/tutor-objectstorage"
    tutor plugins disable rustfs
    tutor plugins enable objectstorage
    pip uninstall tutor-rustfs   # optional, once you've confirmed the new plugin works

    # 3. Re-apply the captured values under the new names, in ONE save, with
    #    BOTH secret keys (see "Set both secret keys" in the tutor-minio
    #    section). Bucket names and QUERYSTRING_AUTH lose the RUSTFS_ infix;
    #    everything else becomes OBJSTORAGE_RUSTFS_*. Use your printed values.
    tutor config save \
        --set OBJSTORAGE_BACKEND=rustfs \
        --set OBJSTORAGE_BUCKET_NAME=openedx \
        --set OBJSTORAGE_FILE_UPLOAD_BUCKET_NAME=openedxuploads \
        --set OBJSTORAGE_VIDEO_UPLOAD_BUCKET_NAME=openedxvideos \
        --set OBJSTORAGE_GRADES_BUCKET_NAME=openedxgrades \
        --set OBJSTORAGE_OPENEDX_LEARNING_BUCKET_NAME=openedxlearning \
        --set OBJSTORAGE_QUERYSTRING_AUTH=true \
        --set OBJSTORAGE_RUSTFS_HOST=files.example.com \
        --set OBJSTORAGE_RUSTFS_CONSOLE_HOST=rustfs.example.com \
        --set OBJSTORAGE_RUSTFS_REGION=us-east-1 \
        --set OBJSTORAGE_RUSTFS_DOCKER_IMAGE=docker.io/rustfs/rustfs:1.0.0 \
        --set OBJSTORAGE_RUSTFS_RC_DOCKER_IMAGE=docker.io/rustfs/rc:v0.1.36 \
        --set OBJSTORAGE_RUSTFS_UID=10001 \
        --set OBJSTORAGE_RUSTFS_GID=10001 \
        --set OBJSTORAGE_AWS_SECRET_ACCESS_KEY=<your captured RUSTFS_AWS_SECRET_ACCESS_KEY> \
        --set OPENEDX_AWS_SECRET_ACCESS_KEY=<your captured RUSTFS_AWS_SECRET_ACCESS_KEY>

    # 4. Confirm the secret matches before relaunching.
    tutor config printvalue OPENEDX_AWS_SECRET_ACCESS_KEY

    tutor local launch   # reuses the existing `rustfs` bind-mounted volume unchanged

``RUSTFS_DISCOVERY_BUCKET_NAME`` has no separate step: it's computed from
whether the ``discovery`` plugin is enabled, now under
``OBJSTORAGE_DISCOVERY_BUCKET_NAME``.

.. note::

   **Old course exports in the public bucket.** tutor-rustfs (and older
   versions of this plugin) wrote course exports to the public bucket under
   ``user_tasks/``; this plugin writes new ones to the private
   ``OBJSTORAGE_IMPORT_EXPORT_BUCKET_NAME`` bucket. The stale tarballs (each a
   full course export) stay readable by anyone who knows their key until you
   delete them::

       S="$(tutor config printvalue OPENEDX_AWS_SECRET_ACCESS_KEY)" \
       docker run --rm -e S --network "$(tutor config printvalue LOCAL_PROJECT_NAME)_default" \
           --entrypoint sh docker.io/rustfs/rc:v0.1.36 -e -c '
       rc alias set rustfs http://rustfs:9000 openedx "$S"
       rc rm --recursive --force rustfs/openedx/user_tasks/ || true'

   (The MinIO and filesystem migrations above already route these to the
   private bucket.)

From tutor-contrib-s3 (optional)
--------------------------------

``tutor-contrib-s3`` is an independently maintained plugin and is not
superseded by this one — nothing requires you to move off it. If you want
to anyway, for the convenience of one unified plugin across your whole
Open edX footprint, the key mapping is:

.. list-table::
   :header-rows: 1

   * - ``tutor-contrib-s3`` key
     - ``tutor-objectstorage`` key
   * - ``S3_HOST``
     - ``OBJSTORAGE_EXTERNAL_S3_ENDPOINT_HOST``
   * - ``S3_PORT``
     - ``OBJSTORAGE_EXTERNAL_S3_PORT``
   * - ``S3_REGION``
     - ``OBJSTORAGE_EXTERNAL_S3_REGION``
   * - ``S3_USE_SSL``
     - ``OBJSTORAGE_EXTERNAL_S3_USE_SSL``
   * - ``S3_STORAGE_BUCKET``
     - ``OBJSTORAGE_BUCKET_NAME`` (shared across all backends now)
   * - ``S3_FILE_UPLOAD_BUCKET``
     - ``OBJSTORAGE_FILE_UPLOAD_BUCKET_NAME`` (shared)
   * - ``S3_GRADE_BUCKET``
     - ``OBJSTORAGE_GRADES_BUCKET_NAME`` (shared)
   * - ``S3_PROFILE_IMAGE_BUCKET``
     - ``OBJSTORAGE_EXTERNAL_S3_PROFILE_IMAGE_BUCKET`` (same empty-means-
       local-filesystem behavior; defaults to the shared bucket instead of
       empty)
   * - ``S3_PROFILE_IMAGE_CUSTOM_DOMAIN``
     - ``OBJSTORAGE_EXTERNAL_S3_PROFILE_IMAGE_CUSTOM_DOMAIN``
   * - ``S3_ADDRESSING_STYLE``
     - ``OBJSTORAGE_EXTERNAL_S3_ADDRESSING_STYLE``
   * - ``S3_CUSTOM_DOMAIN``
     - ``OBJSTORAGE_EXTERNAL_S3_CUSTOM_DOMAIN``
   * - ``OPENEDX_AWS_ACCESS_KEY`` / ``OPENEDX_AWS_SECRET_ACCESS_KEY``
     - Same names, still set by hand — this plugin's ``external_s3``
       backend contributes nothing to them either, exactly like
       ``tutor-contrib-s3``.

**This is a real behavior change, not just a rename**: this plugin's
bucket model is the fuller 6-bucket one (adds video-upload and
openedx-learning buckets, which ``tutor-contrib-s3`` never had), so you'll
need to create 2 more buckets. ``S3_SIGNATURE_VERSION``,
``S3_DEFAULT_ACL``, and ``S3_REQUEST_CHECKSUM_CALCULATION`` are no longer
configurable — they're hardcoded to the same values ``tutor-contrib-s3``
already defaults to (``s3v4``, unset/``None``, ``when_required``), so this
should be a no-op for anyone who never changed them away from the default.

MinIO in gateway mode (``MINIO_GATEWAY`` set) kept its objects in the
external account, not in MinIO's volume: configure the ``azure`` or
``external_s3`` backend against that same account instead of migrating.
