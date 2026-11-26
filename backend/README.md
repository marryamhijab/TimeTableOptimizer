# TimeTableOptimizer Backend

FastAPI backend foundation for the TimeTableOptimizer web application. This
part establishes configuration, logging, HTTP health checks, and asynchronous
MongoDB connectivity with Beanie. Timetable generation, clash handling, and
other business features are not included.

## Technology

- Python 3.12 (3.13 is also suitable)
- FastAPI and Uvicorn
- MongoDB with PyMongo's asynchronous client and Beanie ODM
- Pydantic Settings
- Pytest and HTTPX

## Structure

```text
backend/
├── app/
│   ├── api/routes/       # Versioned HTTP routes
│   ├── core/             # Settings, logging, exception handlers
│   ├── database/         # MongoDB lifecycle and Beanie initialization
│   ├── models/           # Reserved for future Beanie documents
│   ├── schemas/          # API schemas
│   ├── services/         # Future business services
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

Available settings:

| Variable | Development default | Purpose |
| --- | --- | --- |
| `APP_NAME` | `TimeTableOptimizer API` | FastAPI title |
| `APP_VERSION` | `1.0.0` | API version |
| `ENVIRONMENT` | `development` | Deployment environment label |
| `DEBUG` | `true` | FastAPI debug mode |
| `API_V1_PREFIX` | `/api/v1` | API route prefix |
| `DATABASE_URL` | `mongodb://localhost:27017` | MongoDB connection URI |
| `DATABASE_NAME` | `timetable_optimizer` | Database name |
| `CORS_ORIGINS` | `["http://localhost:3000","http://localhost:5173"]` | JSON array of allowed frontend origins |
| `LOG_LEVEL` | `INFO` | Console log level |

Set environment variables in the process environment to override `.env`.
Never commit credentials; `.env` is ignored by Git.

## MongoDB

The application does not install or manage MongoDB Server. Startup attempts a
real database ping and Beanie initialization. If MongoDB is unavailable, the
API still starts so liveness remains available; readiness returns HTTP 503
until MongoDB can be reached.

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

Use the development defaults `mongodb://localhost:27017` and
`timetable_optimizer`.

### MongoDB Atlas

Create an Atlas cluster and database user, and allow the developer machine's
IP address in the Atlas network access list. Put the Atlas connection string
and database name in `backend\.env`, for example:

```dotenv
DATABASE_URL=mongodb+srv://<username>:<password>@<cluster-host>/?retryWrites=true&w=majority
DATABASE_NAME=timetable_optimizer
```

URL-encode special characters in the username or password. Keep the URI
private and do not commit it. The application uses the configured URI directly;
switching between local MongoDB and Atlas requires no source changes.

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

## Tests

The default test suite uses mocked database connectivity and does not require
a live MongoDB instance:

```powershell
python -m pytest
```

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
