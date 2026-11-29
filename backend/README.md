# TimeTableOptimizer Backend

FastAPI backend for the TimeTableOptimizer web application. Module 1 includes
catalog management, allocation import and confirmation, timetable generation,
generation-alternative persistence and selection, semester-wise smart off-day
adjustment, and persistence and retrieval of final timetable versions.
Generation and persistence are separate API operations: generating alternatives
returns them in the response; a caller explicitly submits alternatives to the
persistence endpoint when it wants a stored generation run.

## Technology

- Python 3.12 (3.13 is also suitable)
- FastAPI and Uvicorn
- MongoDB with PyMongo's asynchronous client and Beanie ODM
- Pydantic Settings
- Multipart uploads with `python-multipart`; XLSX/XLS parsing with `openpyxl` and `xlrd`
- Pytest and HTTPX

## Structure

```text
backend/
├── app/
│   ├── api/routes/       # Versioned HTTP routes
│   ├── core/             # Settings, logging, exception handlers
│   ├── database/         # MongoDB lifecycle and Beanie initialization
│   ├── models/           # Catalog, timetable, validation and workflow documents
│   ├── schemas/          # API schemas
│   ├── services/         # Catalog, allocation import, generation and persistence
│   └── main.py           # FastAPI application factory and entry point
├── tests/
├── .env                  # Local, ignored configuration
└── requirements.txt
```

## Requirements and setup (Windows PowerShell)

Install Python 3.12 or 3.13 and make sure the Python launcher (`py`) is
available. From the repository root:

```powershell
Set-Location .\backend
py -3.12 -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If PowerShell prevents environment activation, either allow local scripts for
the current user according to your organization's policy, or skip activation
and run `.\venv\Scripts\python.exe` in place of `python`.

## Environment configuration

The backend reads `backend\.env` (independent of the current working
directory). A safe development version is provided. Copy `.env.example` if
you need to recreate it:

```powershell
Copy-Item .env.example .env
```

Settings are supplied using these environment variable names:

| Variable | Purpose |
| --- | --- |
| `APP_NAME` | FastAPI title |
| `APP_VERSION` | API version |
| `ENVIRONMENT` | Deployment environment label |
| `DEBUG` | FastAPI debug mode |
| `API_V1_PREFIX` | API route prefix |
| `DATABASE_URL` | MongoDB connection URI |
| `DATABASE_NAME` | Database name |
| `CORS_ORIGINS` | JSON array of allowed frontend origins |
| `LOG_LEVEL` | Console log level |
| `ALLOCATION_UPLOAD_MAX_BYTES` | Maximum allocation source-file size (capped at 50 MiB) |
| `ALLOCATION_UPLOAD_STORAGE_DIRECTORY` | Local source-file storage directory |

Unset settings use the application's development defaults. Process environment
variables override values loaded from `backend\.env`. Keep credentials in a
local or managed secret store; never commit them or include their values in
documentation.

## MongoDB

The application does not install or manage MongoDB Server. Startup attempts a
real database ping and Beanie initialization, including the registered
document collections and their indexes. If MongoDB is unavailable, the
API still starts so liveness remains available; readiness returns HTTP 503
until MongoDB can be reached.

## Database document foundation

Beanie documents are grouped by domain in `app\models` and registered together
with the application database lifecycle. The current registry covers academic
catalog and policy records, timetable snapshots and audit history, import
mapping, validation inputs and findings, multi-timetable resolution, and
publication coordination and confirmed allocation rows (46 MVP document
models). The advanced `shared_resource_allocations` collection remains a
future enhancement and is not registered for MVP initialization.

ObjectId relationships are stored as references rather than embedded domain
records. The async helper `app.services.references.validate_document_references`
checks declared references against MongoDB and accepts a PyMongo session so
callers can include checks in a transaction. Persistence services must call it
before writing documents with declared references; raw Beanie writes do not
automatically enforce cross-collection references. Embedded meeting
requirements, actor identities, and immutable policy snapshots remain
embedded values.

Models define Pydantic field validation and Beanie/PyMongo indexes; services
implement the Module 1 allocation, generation, alternative-selection,
off-day-adjustment, and timetable-version workflows described below. Some
registered documents support validation, coordinated resolution, or publication
concepts for later modules; their presence does not mean those later workflows
are implemented. UTC-aware datetimes are required; the pinned `tzdata` package
supplies IANA timezone data on Windows.

### Local MongoDB

Install MongoDB Community Server using the official MongoDB documentation.
If installed as a Windows service, start it from an elevated PowerShell
session if required:

```powershell
Start-Service MongoDB
```

Alternatively, if `mongod.exe` is on `PATH`, create a data directory and run
the server in its own terminal:

```powershell
New-Item -ItemType Directory -Force C:\data\db
mongod --dbpath C:\data\db
```

For local development, configure `DATABASE_URL` and `DATABASE_NAME` for the
local MongoDB instance, or rely on the application's development defaults.

### MongoDB Atlas

For ordinary application use with Atlas, provide `DATABASE_URL` and
`DATABASE_NAME` through a secure local or managed configuration source. Never
paste credentials into documentation, source control, or shared command
history. Staging integration tests use separate `TTO_STAGING_*` settings and
must not use the application's ordinary database configuration.

## Run the API

From `backend` with the virtual environment active:

```powershell
python -m uvicorn app.main:app --reload
```

Open Swagger at <http://127.0.0.1:8000/docs> or ReDoc at
<http://127.0.0.1:8000/redoc>.

### Health endpoints

- `GET /api/v1/health/live` reports that the API is serving requests.
- `GET /api/v1/health/ready` pings MongoDB and returns HTTP 503 if it is
  unavailable.

## Catalog management API

The versioned API exposes CRUD routes under `/api/v1/catalog` for departments,
programs, academic terms, sections, courses, course offerings, faculty, rooms,
room allocations, faculty availability, and scheduling constraints. Each
resource supports paginated `GET` collection responses (`page` and `page_size`,
maximum page size 100 and maximum offset 100,000), filtered list queries for
documented resource fields, `POST`,
`GET /{document_id}`, `PATCH /{document_id}`, and `DELETE /{document_id}`.
DELETE deactivates or archives a record rather than physically removing
referenced catalog data. Every catalog mutation updates its applicable
`validation_scope_revisions` in the same MongoDB transaction as the document
write. Catalog writes therefore require a MongoDB deployment that supports
transactions; the API fails closed when that guarantee is unavailable.

Catalog records return UTC `created_at`/`updated_at` and actor fields. Until
authentication is implemented, API writes use the stable system actor
`timetable_optimizer`. Duplicate keys return HTTP 409, invalid field values or
references return HTTP 422, and missing records return HTTP 404.

The institution-level faculty availability default is represented by an active
scheduling constraint with code `FACULTY_AVAILABILITY_DEFAULT` and the typed
`faculty_availability_default` value. No active record means the policy is
unconfigured; callers must not infer a default. Explicit unavailable windows
take precedence during generation candidate evaluation.

## Allocation import API

The allocation import workflow accepts XLSX, XLS, and CSV files only. Uploads
are bounded by `ALLOCATION_UPLOAD_MAX_BYTES`, validated by extension and
content, and written to the configured local storage directory using
server-generated names. The database stores a storage key and file hash rather
than the file itself; API responses never disclose the storage path. XLSX and
XLS workbooks can contain multiple sheets. Extracted rows, source locations,
raw values, and parsing issues are kept in a versioned editable draft.

- `POST /api/v1/allocation-imports` accepts multipart fields `file`,
  `department_id`, and `academic_term_id`.
- `GET /api/v1/allocation-imports/{import_id}` returns import and parser status.
- `GET /api/v1/allocation-imports/{import_id}/preview` returns paginated draft
  rows.
- `GET /api/v1/allocation-imports/{import_id}/summary` returns detected
  semesters and component counts.
- `POST /api/v1/allocation-imports/{import_id}/rows`,
  `PATCH /api/v1/allocation-imports/{import_id}/rows/{row_id}`, and
  `DELETE /api/v1/allocation-imports/{import_id}/rows/{row_id}` create a new
  immutable draft revision and require the expected current revision.
- `PUT /api/v1/allocation-imports/{import_id}/general-rooms` sets the
  department allocation's active general candidate rooms and creates a new
  draft revision. Candidate IDs are copied consistently to each row; a row's
  specific room pin and source room label remain separate.
- `POST /api/v1/allocation-imports/{import_id}/validate` validates canonical
  department/term scope, row mappings and catalog relationships, active rooms,
  component data, meeting details, and semester off-day preferences. Errors
  include row identity and source location where available.
- `POST /api/v1/allocation-imports/{import_id}/confirm` accepts the expected
  draft revision, one off-day count per represented semester, and configured
  university working weekdays. It creates a complete snapshot and confirmed
  rows in one MongoDB transaction. Persisted row count and content hash are
  verified before the draft is marked confirmed. Retrying a completed
  confirmation returns its existing snapshot; concurrent races are rejected.
- `GET /api/v1/allocation-imports/{import_id}/confirmed` retrieves the latest
  verified snapshot and paginated confirmed rows. Pass `snapshot_revision` to
  retrieve a particular snapshot revision.

Credit notation is preserved, and recognized theory/lab credits become
separate draft component rows. Meeting duration is not inferred from credit
hours. Unrecognized or incomplete rows remain visible with warnings. General
room candidates and specific room pins remain distinct. General candidates
are not permission grants, and a specific room is never replaced by a general
candidate. Confirmation checks that selected rooms exist and are active; room
suitability and catalog allocation permissions are checked during generation
preparation. Confirmation requires source-to-canonical provenance for program,
section, course, and instructor mappings, plus the canonical department and
academic-term scope selected for the import.

The project does not yet have a central university working-weekday setting.
The confirmation caller supplies the configured working weekdays. These days
are the solver's eligible scheduling days, not user-selected off days.
Off-day counts are stored independently for each semester, and the adjustment
solver chooses the actual weekdays while retaining the required meetings.

Confirmed snapshots and rows are append-only through the confirmation service;
normal application paths do not expose update, replace, or delete operations
for them. This is not protection against privileged raw MongoDB writes.

Parsing is bounded to 20,000 normalized component rows and 500,000 workbook
cells. Source cell values longer than 4,096 characters are truncated in draft
preview data with a warning; the stored source file remains unchanged. Excel
formula cells are preserved as raw source values and are not recalculated.

**Security limitation:** these endpoints currently have no authentication or
department-level authorization and are unsuitable for production or public
access. Source files are stored locally; deployment-specific access controls,
backup, and retention policies must be configured before production use.

## Timetable generation API

`POST /api/v1/generation/alternatives` accepts either the existing
department/term/semester catalog scope or a `confirmed_snapshot_id` together
with its department and academic term. Confirmed-snapshot generation loads and
verifies the immutable snapshot and persisted rows, then includes every
represented semester in one department-wide run. Snapshot room pins, selected
general room candidates, and fixed meeting times are enforced as hard
constraints alongside catalog room suitability and allocation permissions.

The endpoint returns feasible timetable alternatives, score breakdowns, search
status, catalog snapshot hash, confirmed snapshot ID/content hash when used, and
execution metadata. Every alternative covers the complete loaded scope and
includes a deterministic alternative ID bound to its assignments and snapshot
hash.
Infeasible and incomplete searches are represented by the response status;
alternatives found before a timeout are retained in the response. Generation
is in memory at this endpoint; it does not automatically create a database
generation run.

The separate persistence workflow is:

- `POST /api/v1/generation/alternatives/persist` accepts a generation scope,
  snapshot and policy hashes, run counts, and alternatives, then persists a
  `GenerationRun` and its `GenerationAlternative` records transactionally.
- `GET /api/v1/generation/runs/{run_id}` retrieves a run and its alternatives;
  `GET /api/v1/generation/runs/{run_id}/alternatives` lists only its
  alternatives.
- `POST /api/v1/generation/runs/{run_id}/select` validates that the deterministic
  alternative belongs to that run, marks it selected, and returns its
  assignments. Selection alone does not create a timetable version.

`GET /api/v1/generation/off-day-adjustments/semesters` returns the semesters
and operating weekdays in a verified confirmed snapshot.
`POST /api/v1/generation/off-day-adjustments` accepts the selected alternative
and one off-day count per semester. For a persisted alternative, include its
generation run ID, alternative ID, assignments, and provenance hashes. The
route validates and selects that stored alternative, then uses its persisted
assignments. Without a run ID, the service validates the supplied assignments
and deterministic alternative ID directly. The CP-SAT solver chooses actual
off weekdays, keeps every weekly meeting, and preserves availability, clash,
fixed-time, fixed-room, room-suitability, allocation-permission, and
operating-hour constraints. It prefers to retain the selected alternative's
existing assignments when feasible.

Successful adjustment atomically saves the selected alternative as version 1
and the adjusted result as version 2 of a new draft department timetable,
including the confirmed snapshot hash, generation-scope revisions, off-day
preferences, selected alternative and generation-run provenance, and audit
events. The original alternative is not modified.
`GET /api/v1/generation/off-day-adjustments/versions/{version_id}` verifies
the persisted entry count and content hash before returning a version.
This workflow does not approve or publish timetables or perform coordinated
cross-timetable clash resolution.

**Security limitation:** the generation and off-day adjustment endpoints
currently have no authentication or department-level authorization. They are
unsuitable for production or public access until authentication and
authorization are implemented. Do not treat CORS or selected scope identifiers
as access control.

## Tests

Run the offline backend suite from `backend`. The marker excludes Atlas tests;
the staging integration flag must remain disabled:

```powershell
$env:TTO_MONGODB_INTEGRATION_TESTS = "0"
.\venv\Scripts\python.exe -m pytest -m "not mongodb_integration" -q
```

The verified offline regression result for this implementation was 420 passed,
0 failed, 0 skipped, with 3 Atlas tests deselected. The staging fixture safety
suite separately passed 80 tests.

### Opt-in Atlas staging integration tests

The staging integration fixture is disabled unless
`TTO_MONGODB_INTEGRATION_TESTS` is exactly `1`. It reads only these process
environment variables; it never falls back to `backend\.env`:

- `TTO_STAGING_MONGODB_URI`: the dedicated staging cluster URI, supplied through
  a secret manager or secure process environment.
- `TTO_STAGING_RUN_ID`: a fresh UUID in 32-character lowercase hexadecimal form.
- `TTO_STAGING_DATABASE_NAME`: exactly `tto_s_<TTO_STAGING_RUN_ID>` (38 UTF-8
  bytes maximum, preserving the full 32-character run ID).

The fixture validates the URI, rejects TLS-disabling options, and forces TLS
certificate and hostname verification. It pins each validated host, port, and
address in its dedicated asyncio event loop, so the MongoDB driver cannot
re-resolve a seed to a different address or port during connection. For SRV
URIs, only the initially validated host/port targets are accepted; a changed
target set fails closed and requires a fresh staging run. DNS failures and
non-public addresses fail closed. It refuses to run if any registered model
collection already contains documents, initializes all 46 MVP models, verifies
the required unique scope-key index, and checks transaction commit and
rollback.
Before Beanie initialization, the fixture also checks the staging client's
`connectionStatus` after the initial ping. It logs only
`staging_authentication_verified=True` or `staging_authentication_verified=False`;
a false result aborts setup before Beanie's `buildInfo` request. A true result
confirms MongoDB reports an authenticated user, without exposing identity or
roles. For the specific `buildInfo` failure `8000/AtlasError`, the command
listener logs only a fixed sanitized category derived from `errmsg`; it never
logs server-supplied message text or response fields. The classifier recognizes
Atlas's documented `bad auth` and `authentication failed` wording.
Integration tests receive a restricted `mongo_staging` API, not raw database
or client handles or the cleanup ownership registry. It supports
`insert_document`, Pydantic-validated `insert_model_document`, scoped reads,
allowlisted production generation/off-day service calls, and cleanup helpers.
Public Beanie collection access through model settings is blocked except during
the fixture's exception-safe service-access window. Collection writes in that
window are allowlisted, carry a private run-ownership marker, and track exact
document IDs; updates are filtered by the owner marker and cannot alter it.
Teardown deletes only exact tracked IDs that also match the current run's
ownership marker. Unsupported destructive collection operations are blocked.
This also covers inserts whose server acknowledgement is ambiguous.
PyMongo loggers are disabled for the fixture lifetime so driver telemetry cannot
emit endpoint details, then their prior logging state is restored during teardown.
The fixture restores the registered Beanie models' previous database bindings
after teardown or failed setup. It never drops a collection, database, or
index.

With staging enabled, pytest must be invoked using exactly
`-m mongodb_integration`; mixed ordinary/integration runs and pytest-xdist
workers are rejected. The fixture also holds a local process lock. For
cross-host isolation, it atomically inserts a reserved lock record into the
existing `validation_scope_revisions` collection. Before inserting, it
verifies the live `uq_validation_scope_key` unique index and also uses a fixed
sentinel `_id` protected by MongoDB's mandatory `_id` index. The lock is
released only when its exact owner token matches. It has no automatic expiry or
lock stealing. A crash can leave a stale lock, in which case setup fails
closed.

This fixture is an isolation aid, not a Python sandbox. Integration tests must
be trusted and must use only the `mongo_staging` API; do not construct another
MongoDB client or access private Beanie internals. Keep the staging database
dedicated to this run and use network egress controls as an additional boundary.

In PowerShell, generate a fresh UUID for each process, inject the URI securely,
and then run only the marked tests serially:

```powershell
$env:TTO_MONGODB_INTEGRATION_TESTS = "1"
$env:TTO_STAGING_RUN_ID = [guid]::NewGuid().ToString('N')
$env:TTO_STAGING_DATABASE_NAME = "tto_s_$env:TTO_STAGING_RUN_ID"
.\venv\Scripts\python.exe -m pytest -m mongodb_integration tests\integration\test_mongodb_staging.py -q
```

The `TTO_STAGING_MONGODB_URI` setting must be injected securely; its value
should never be placed in documentation or printed. The database name must
match the fresh run ID and must not exceed 38 UTF-8 bytes. The verified Atlas
integration file contains 3 tests covering model initialization, generation
alternative persistence/selection, and final adjusted timetable persistence
and retrieval.

If integration mode is enabled without valid staging settings, pytest fails
before constructing a database client. Do not reuse a run ID while another
process may be using its database. A fresh, empty staging database with
transaction support is required.

### Recovering an abandoned staging lock

The fixture never removes or replaces an existing lock automatically. First
confirm that the staging run has stopped on every host that could use this
database. Inspect the reserved record in `validation_scope_revisions`:

```javascript
db.validation_scope_revisions.findOne({
  scope_key: "__tto_mongodb_staging_lock__"
})
```

Only after verifying it is abandoned, remove that exact record using its `_id`
and the matching owner token from the inspected record:

```javascript
db.validation_scope_revisions.deleteOne({
  _id: ObjectId("<inspected _id>"),
  scope_key: "__tto_mongodb_staging_lock__",
  staging_owner_token: "<inspected owner token>"
})
```

Never delete the collection or its indexes to recover a lock.

## Troubleshooting

- **`mongod` is not recognized or the service is missing:** MongoDB Server is
  not installed or its executable is not on `PATH`. Install/start it using
  the official MongoDB instructions, or configure an Atlas URI.
- **Readiness returns HTTP 503:** Check the API logs, `DATABASE_URL`,
  `DATABASE_NAME`, local service status, Atlas IP access list, and Atlas
  database-user credentials.
- **Atlas SRV/DNS errors:** Confirm DNS connectivity and that the URI begins
  with `mongodb+srv://`; check any VPN or network DNS restrictions.
- **PowerShell activation is blocked:** Use the virtual environment's full
  executable path instead of changing the machine-wide execution policy.
- **Port 8000 is occupied:** Start Uvicorn with `--port 8001` and use the new
  port in the browser.
