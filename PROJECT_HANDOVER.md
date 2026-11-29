# TimeTableOptimizer — Complete Project Handover

## 1. Project Overview

TimeTableOptimizer is a university timetable management and optimization system designed to generate feasible academic timetables, manage allocation data, detect scheduling conflicts, support timetable adjustments, and maintain timetable versions.

The system is being developed as a modular backend and frontend application.

The backend is responsible for:
- Allocation data management.
- Timetable generation and optimization.
- Resource and scheduling constraint validation.
- Timetable alternative persistence and selection.
- Semester-wise off-day configuration.
- Smart timetable adjustment.
- Clash detection (planned module).
- Timetable version history (planned module).
- APIs required by the frontend.

The frontend is developed separately by another team member.

The backend must remain modular, maintainable, testable, and suitable for future extension.

---

## 2. Technology Stack

### Backend
- Python 3.12
- FastAPI
- Pydantic
- Beanie ODM
- MongoDB Atlas
- PyMongo
- Google OR-Tools CP-SAT
- Pytest
- HTTPX

### Optimization
Google OR-Tools CP-SAT is used for timetable constraint solving and optimization.

### Database
MongoDB Atlas is used for persistent application data.

### Development Environment
- Windows
- PowerShell
- Python virtual environment
- Git and GitHub

Always inspect the actual project configuration before assuming a dependency, environment variable, or implementation detail.

---

## 3. Project Structure

Repository root:

`TimeTableOptimizer/`

Backend:

`TimeTableOptimizer/backend/`

Important backend directories:

- `app/api/routes/` — FastAPI route definitions.
- `app/models/` — Beanie database models.
- `app/schemas/` — Pydantic request and response schemas.
- `app/services/` — Business logic and application services.
- `app/core/` — Configuration and shared core functionality.
- `tests/` — Backend unit and integration tests.
- `tests/integration/` — Opt-in MongoDB integration tests.

Important documentation:

- `README.md`
- `backend/README.md`
- `PROJECT_HANDOVER.md`

The actual repository structure is the source of truth. Inspect it before modifying or adding modules.

---

# 4. Assigned Backend Module 1 — COMPLETED

## Allocation Management, Timetable Generation and Smart Adjustment

This module has been implemented and verified.

### 4.1 Allocation Upload

Implemented functionality:

- XLSX, XLS and CSV allocation file support.
- Upload validation.
- File storage and hashing.
- Allocation draft creation.
- Allocation revision handling.
- Preview of uploaded allocation data.
- Allocation summary.
- Row-level editing and management.

### 4.2 Allocation Validation and Confirmation

Implemented functionality:

- Allocation validation.
- Validation error reporting.
- Confirmation workflow.
- Verified allocation snapshots.
- Confirmed allocation records.
- Data integrity checks.

Only validated and confirmed allocation data should be used as the source for timetable generation.

### 4.3 Timetable Generation

Implemented functionality:

- Generation input construction.
- Verified allocation snapshot integration.
- Course, faculty and room compatibility checks.
- Availability and policy snapshots.
- CP-SAT constraint solving.
- Exactly-one assignment constraints.
- Resource no-overlap constraints.
- Off-day constraints.
- Warm-start support.
- Alternative generation using no-good constraints.
- Timetable scoring and soft-constraint evaluation.

### 4.4 Generation Alternatives

Implemented functionality:

- GenerationRun persistence.
- GenerationAlternative persistence.
- Deterministic alternative identifiers.
- Alternative retrieval.
- Generation run retrieval.
- Alternative selection.
- Selected alternative lifecycle management.
- Integrity verification.

Important distinction:

The generation endpoint that calculates timetable alternatives and the explicit persistence workflow are separate operations.

Do not assume that generating alternatives automatically persists them. Follow the existing persistence API and service workflow.

### 4.5 Semester-wise Independent Off-Days

Implemented functionality:

- Eligible semester retrieval.
- Independent off-day configuration for each semester.
- CP-SAT-based selection of active weekdays.
- Existing hard constraints preservation.
- Meeting preservation.
- Existing assignment and resource constraints preservation.
- Minimization of unnecessary timetable changes.

Each semester can have its own off-day configuration.

### 4.6 Smart Timetable Adjustment

Implemented functionality:

- Adjustment based on a selected generation alternative.
- Generation run provenance preservation.
- Baseline timetable version creation.
- Adjusted timetable version creation.
- Transactional persistence.
- Final adjusted timetable retrieval.
- Integrity validation.
- Meeting and resource assignment preservation.
- Saved semester-wise off-day settings.

The adjustment workflow uses the selected persisted alternative as its source.

---

# 5. Module 1 Verification Results

The following verification has been completed.

### Offline Backend Regression

- Total collected: 423
- Passed: 420
- Failed: 0
- Skipped: 0
- Atlas integration tests deselected: 3

### Staging Fixture Safety

- 80 tests passed.

### MongoDB Atlas Integration

- 3 integration tests passed in the final combined Atlas workflow.

These tests verified actual persistence and retrieval workflows through isolated staging infrastructure.

### Additional Checks

- Python syntax compilation passed.
- `git diff --check` passed.
- Documentation review completed.

The staging tests use ownership-scoped test data and cleanup. They must not be redirected to production databases.

These results represent the verification performed at the time of this handover. Rerun tests after making relevant changes.

---

# 6. MongoDB Atlas Staging Safety

The backend includes a controlled MongoDB staging integration fixture.

Important rules:

1. Never use the production database for integration tests.
2. Never drop production databases or collections.
3. Use the dedicated staging configuration.
4. Use a fresh staging database name for each test run.
5. The staging database name must not exceed 38 UTF-8 bytes because of the Atlas constraint encountered during testing.
6. Preserve the fixture's isolation and ownership protections.
7. Do not bypass fixture-controlled writes.
8. Do not weaken cleanup or ownership validation.
9. Do not expose MongoDB URIs, passwords or credentials.

The staging fixture includes protections for:
- Test-owned records.
- Owner-scoped reads and updates.
- Controlled inserts.
- Exact-ID cleanup.
- Restricted collection operations.
- Transaction and isolation checks.

Before changing this infrastructure, inspect:

- `tests/conftest.py`
- `tests/staging_config.py`
- `tests/test_staging_fixture_safety.py`
- `tests/integration/test_mongodb_staging.py`

Do not modify the staging safety infrastructure without a demonstrated requirement and regression coverage.

---

# 7. Remaining Backend Modules

The following modules are planned and must be implemented after reviewing the existing architecture.

## Module 2 — Timetable Clash Detection

### Objective

Implement a reliable clash detection system that identifies scheduling conflicts in generated, selected, adjusted and subsequently managed timetables.

Clash detection must be based on actual timetable assignments and resource relationships.

### Required Conflict Categories

At minimum, investigate and support:

1. Faculty clashes:
   A faculty member assigned to overlapping timetable meetings.

2. Room clashes:
   A room assigned to multiple overlapping meetings.

3. Section clashes:
   A section scheduled for overlapping meetings.

4. Student/cohort clashes:
   Where student group or cohort information exists, detect overlapping meetings that affect the same group.

5. Scheduling rule violations:
   Detect violations of applicable institutional scheduling policies.

6. Cross-department clashes:
   Investigate conflicts involving shared faculty, rooms or student groups across departments, where the required data and access are available.

### Time Overlap Logic

For two meetings on the same day, an overlap exists when:

`start_a < end_b AND start_b < end_a`

Meetings on different days do not overlap.

Boundary-touching meetings should not be treated as overlapping if one meeting ends exactly when another begins, unless a separate institutional transition-time rule requires a buffer.

### Implementation Requirements

1. Inspect existing timetable, course, faculty, room and section models.
2. Reuse existing relationships and identifiers.
3. Do not duplicate existing data unnecessarily.
4. Define clear conflict categories and severity.
5. Include conflicting timetable entries and relevant resource information in the result.
6. Provide structured conflict reports.
7. Support checking a complete timetable.
8. Support checking relevant changes when appropriate.
9. Add API endpoints for frontend consumption.
10. Add service-level tests and API tests.
11. Add integration tests where database behavior requires verification.

### Important Design Rule

Start with read-only clash detection.

Do not automatically modify, delete, reschedule or overwrite timetable entries during conflict detection.

Conflict detection and conflict resolution must be treated as separate responsibilities.

### Future Extension

After reliable detection is complete, a separate conflict-resolution workflow may be developed to suggest or apply feasible changes using the existing optimization engine.

Any resolution workflow must preserve hard constraints and existing timetable integrity.

---

## Module 3 — Timetable Version History

### Objective

Implement complete timetable version tracking so users can inspect previous timetable states, compare versions and restore an earlier state safely.

The existing timetable version and adjustment persistence functionality must be studied and reused.

Do not create a second independent versioning system if the existing models can be extended safely.

### Required Functionality

1. Maintain a history of timetable versions.
2. Record version number and timetable identity.
3. Record creation timestamp.
4. Record the source of each version.
5. Record relevant generation run and alternative references.
6. Record adjustment information where applicable.
7. Maintain version provenance.
8. Retrieve all versions for a timetable.
9. Retrieve an individual version.
10. Compare two versions.
11. Display added, removed and modified timetable entries.
12. Identify changes in faculty, room, section, day and time assignments.
13. Restore a previous version safely.

### Version Immutability

Previously saved timetable versions must not be silently overwritten.

Restoring an old version should create a new version representing the restored state rather than deleting or modifying historical records.

For example:

- Version 1: Initial timetable.
- Version 2: Adjusted timetable.
- Version 3: Restored state based on Version 1.

The original Version 1 and Version 2 must remain available.

### Version Comparison

Comparison should identify:

- Added meetings.
- Removed meetings.
- Rescheduled meetings.
- Changed faculty assignments.
- Changed room assignments.
- Changed sections or other relevant meeting properties.
- Changes in timetable policy or off-day configuration, where applicable.

Comparison must use stable entry identifiers or a carefully defined matching strategy.

### Restoration Safety

Before restoring a version:

1. Validate that the source version belongs to the requested timetable.
2. Validate all referenced resources.
3. Verify applicable scheduling constraints.
4. Run clash detection when available.
5. Preserve historical records.
6. Create a new immutable version.
7. Record restoration provenance.

### API Requirements

Provide APIs for:

- Listing timetable versions.
- Retrieving a version.
- Comparing versions.
- Restoring a version.
- Retrieving version provenance.

Exact route paths and schemas must be designed after inspecting the existing API conventions.

### Testing Requirements

Test:

- Version creation.
- Version ordering.
- Version retrieval.
- Comparison correctness.
- Restoration behavior.
- Historical immutability.
- Provenance preservation.
- Invalid version references.
- Transactional persistence.
- Conflict validation during restoration.

---

# 8. Complete Backend Roadmap

The planned backend completion sequence is:

1. Module 1 — Allocation, Generation and Smart Adjustment. COMPLETED.
2. Module 2 — Timetable Clash Detection.
3. Module 3 — Timetable Version History.
4. Cross-module integration.
5. API consistency and validation.
6. Authentication and authorization review/implementation.
7. Database integrity and transaction review.
8. Error handling and logging review.
9. Security review.
10. Full backend regression testing.
11. Frontend API integration support.
12. End-to-end testing.
13. Deployment configuration and production readiness review.

The exact scope of authentication, authorization, publication and other institution-level features must be confirmed against the project's requirements before implementation.

Do not claim the complete product is finished merely because Module 1 is complete.

---

# 9. Development Rules for Future Contributors and Copilot

Before making any changes:

1. Read this entire PROJECT_HANDOVER.md.
2. Read the root README.md.
3. Read backend/README.md.
4. Inspect the current Git status.
5. Inspect the existing models, schemas, routes and services.
6. Understand the current implementation before designing a new one.
7. Identify reusable services and existing constraints.
8. Read related tests.
9. Write a small implementation plan before making changes.

### Code Quality

- Follow the existing project architecture.
- Keep API routes thin.
- Put business logic in services.
- Use Pydantic schemas for validation.
- Use consistent error handling.
- Maintain database integrity.
- Use transactions where required.
- Preserve provenance and relationships.
- Avoid duplicated business logic.
- Avoid unnecessary refactoring.
- Add tests for every new feature and regression fix.

### Database Safety

- Never expose credentials.
- Never inspect or print secret values.
- Never use production data for tests.
- Never drop databases or collections without explicit authorization.
- Do not introduce unapproved migrations.
- Preserve existing data and relationships.

### Git Safety

- Never run destructive Git commands without explicit approval.
- Never reset or discard existing user changes.
- Never use `git clean`.
- Never overwrite unrelated files.
- Do not commit or push unless explicitly requested.

### Copilot Instructions

Copilot must:

1. Read the handover before coding.
2. Inspect the real implementation rather than assuming features are missing.
3. Make actual code changes when implementation is requested.
4. Run relevant tests.
5. Fix genuine defects rather than weakening assertions.
6. Report exact files changed.
7. Report exact test results.
8. Identify remaining limitations.
9. Never claim completion without evidence.

---

# 10. Testing Commands

Run commands from the backend directory using the project's virtual environment.

### Offline Regression

PowerShell:

`$env:TTO_MONGODB_INTEGRATION_TESTS = '0'`

`.\venv\Scripts\python.exe -m pytest -m "not mongodb_integration" -q`

### Focused Test

`.\venv\Scripts\python.exe -m pytest tests/test_example.py -q`

Replace the example path with the relevant test module.

### Python Compilation

Compile relevant changed Python files using the backend virtual environment.

### Git Whitespace Check

From the repository root:

`git diff --check`

### Atlas Integration

Run only through the documented staging configuration and fixture.

Never run Atlas integration tests against production.

Refer to `backend/README.md` and `tests/staging_config.py` for the actual configuration names and instructions.

---

# 11. Current Known Limitations

The following items must not be incorrectly reported as completed:

- Cross-department clash detection is not yet implemented as a dedicated module.
- Complete timetable version history, comparison and restoration are not yet implemented as a dedicated module.
- Authentication and authorization require further review and implementation.
- Coordinated conflict resolution is not implemented.
- Timetable approval and publication workflows are outside the completed Module 1 scope.
- Frontend integration and complete application end-to-end testing remain separate tasks.
- Production deployment and production database verification remain outstanding.

Some underlying timetable version and provenance functionality already exists for generation and adjustment. Future version-history work must extend this functionality rather than duplicate it.

---

# 12. Current Project Status

## Completed

Module 1 backend functionality:
- Allocation upload and confirmation.
- Timetable generation.
- Alternative persistence and retrieval.
- Alternative selection.
- Semester-wise independent off-days.
- Smart timetable adjustment.
- Final adjusted timetable persistence and retrieval.

Verification:
- 420 offline tests passed.
- 80 staging safety tests passed.
- 3 Atlas integration tests passed.
- Python compilation passed.
- Documentation checks passed.

## Next Development Tasks

1. Implement Module 2: Timetable Clash Detection.
2. Implement Module 3: Timetable Version History.
3. Integrate both modules with the existing generation and adjustment workflows.
4. Complete remaining backend security and API requirements.
5. Run full regression and integration testing.
6. Support frontend integration.
7. Complete end-to-end and deployment verification.

## Final Instruction

Treat the current implementation as an existing working foundation.

Do not rebuild Module 1.

Continue development from the actual codebase, preserving its architecture, database relationships, tested workflows and existing user changes.

The next developer should begin by reviewing the repository and planning Module 2 — Timetable Clash Detection.