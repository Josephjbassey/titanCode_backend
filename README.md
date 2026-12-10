# 🚀 TitanCode Technologies — Backend MVP

A production-ready, highly observable FastAPI backend for managing applications, wallets, and real-time notifications.

---

## 🏗️ Architecture & Tech Stack

- **Core**: FastAPI (Python 3.12+)
- **Database**: PostgreSQL with SQLAlchemy 2.0 (Async)
- **Migrations**: Alembic
- **Real-Time**: WebSockets (Pub/Sub with `ConnectionManager`)
- **Security**: JWT (OAuth2 Password Bearer) & RBAC (Role-Based Access Control)
- **Hardening**: 
  - **SlowAPI**: Rate limiting (127.0.0.1 protection)
  - **JSON Logging**: Structured logs for production log aggregators
  - **Middleware**: Request timing & audit logging

---

## ⚡ Quick Start (Docker)

The fastest way to get started is using Docker Compose:

1. **Clone & Configure**:
   ```bash
   cp .env.example .env
   # Edit .env with your secrets
   ```

   For local development, you can keep `ENVIRONMENT=development` and use bootstrap defaults.
   For non-dev environments, you **must** set:
   - `ENVIRONMENT=staging` (or `production`)
   - `FIRST_SUPERUSER_PASSWORD=<strong-unique-password>` (must not be the repo default)
   - `AUTO_SEED_DEFAULT_ADMIN=false` (recommended after initial bootstrap)

2. **Run Services**:
   ```bash
   docker-compose up -d --build
   ```
   *The API will be available at `http://localhost:8000`.*

3. **Explore Documentation**:
   - **Swagger UI**: [http://localhost:8000/docs](http://localhost:8000/docs)
   - **ReDoc**: [http://localhost:8000/redoc](http://localhost:8000/redoc)

---

## 🧑‍💻 Local Setup (without Docker)

You need Python 3.11 or newer (3.12 recommended) and a running **PostgreSQL** database. The Alembic migrations use PostgreSQL features, so SQLite will not work for running the app (the automated tests use SQLite on their own).

```bash
# 1. Create a virtual environment and install dependencies
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 2. Configure the environment
cp .env.example .env
# Edit .env and set at least:
#   SECRET_KEY                 (generate one: openssl rand -hex 32)
#   DATABASE_URL               (e.g. postgresql+asyncpg://postgres:<password>@localhost:5432/titancode)
#   FIRST_SUPERUSER_PASSWORD   (a strong password for the seeded admin)

# 3. Create the database tables
alembic upgrade head

# 4. Run the API with auto-reload
uvicorn main:app --reload --port 8000
```

The API is then at http://localhost:8000 (Swagger UI at `/docs`). `GET /` is a cheap liveness check.

Notes:
- **Redis is optional** for basic local development. The Celery worker is off by default (`START_CELERY_WORKER=false`); emails and notifications run as FastAPI background tasks. Features that use Redis (OTP codes, token revocation, financial settings, replay protection, `/health/ready`) need `REDIS_URL` to point at a running Redis, for example `docker run -p 6379:6379 redis:7-alpine`.
- Run the tests with `pytest -q`. They create their own SQLite file (`titancode_test.db`, git-ignored), so no database setup is needed.
- Before opening a pull request, read [CONTRIBUTING.md](CONTRIBUTING.md).

---

## 🔐 Authentication & Roles

In development/test environments, the system can bootstrap with a **CEO** account:
- **Email**: `admin@titancode.com`
- **Password**: `TitanCodeAdmin123!`

> ⚠️ In non-dev environments, the app now fails fast if `FIRST_SUPERUSER_PASSWORD`
> is left on the default value (`TitanCodeAdmin123!`).

### 🔒 Secure Bootstrap Workflow (Staging/Production)

1. Set secure environment variables before first start:
   ```bash
   ENVIRONMENT=production
   FIRST_SUPERUSER=admin@yourcompany.com
   FIRST_SUPERUSER_PASSWORD='<long-random-password>'
   AUTO_SEED_DEFAULT_ADMIN=true
   ```
2. Start the API once so the admin account is created.
3. Log in as the seeded admin and create a secondary break-glass/admin user.
4. Rotate `FIRST_SUPERUSER_PASSWORD` to a value not used for login (or remove it from runtime secret set).
5. Disable future auto-seeding:
   ```bash
   AUTO_SEED_DEFAULT_ADMIN=false
   ```

See `docs/DEPLOYMENT.md` for environment-by-environment guidance.

### Roles

The roles are defined by the `UserRole` enum in `app/core/domain_enums.py`:

| Role | Summary |
|------|---------|
| **CEO** | Full access to all endpoints (wallets, applications, users, financials). |
| **Admin** | Same administrative access as the CEO. |
| **Manager** | Can approve applications and view member profiles. |
| **Assistant** | Staff role; currently only used for its payout weight in the profit-split logic. |
| **Member** | Access to their own wallet, tasks, applications and profile. |
| **Applicant** | Has applied to join the team; can see their own application status. |
| **Client** | Can request projects and see their own projects, meetings and invoices. |

Exact permissions are enforced per endpoint, so check the endpoint code in `app/api/v1/endpoints/` before relying on this summary.

---

## 📡 Real-Time Notifications (WebSockets)

TitanCode uses WebSockets for instant updates.

**Endpoint**: `ws://localhost:8000/api/v1/notifications/ws/{user_id}`

**Authentication**:
Since standard WebSocket headers are often limited by browsers, we use a query parameter:
`ws://.../ws/USER_ID?token=YOUR_JWT_ACCESS_TOKEN`

**Triggers**:
- Application Approved/Rejected.
- Wallet Credited/Debited.

---

## 📁 File Storage Engine

The system uses a pluggable `BaseStorage` interface.

- **Current Implementation**: `LocalStorage` (saves to `uploads/` directory).
- **Future Ready**: `S3Storage` placeholder included for AWS migration.
- **Storage Rules**:
  - Max Size: 10MB per file.
  - Allowed Formats: Configured via FastAPI File upload.
  - Organization: Sub-folders for `kyc/` and `portfolio/`.

---

## 🛡️ Production Hardening

### 1. Rate Limiting
- **Global**: 60 requests/minute per IP.
- **Auth**: Login (5/min) and Register (10/min) to prevent brute-force.

### 2. Structured Logging
Logs are printed in JSON format to `stdout`:
```json
{"message": "Rate limit exceeded", "request": "POST /api/v1/auth/login", "client_ip": "1.2.3.4", "status_code": 429}
```

### 3. Request Timing
Every response includes an `X-Process-Time` header (in milliseconds) and is logged with the precise execution duration.

---

## 🧪 Testing

We use `pytest` with an in-memory test engine:
```bash
# Inside venv
pytest tests/ -v
```
*Tests automatically bypass rate limiting via the `RATE_LIMIT_ENABLED` env var.*

---

## 📈 Roadmap
- [ ] Implement `S3Storage` class using `boto3`.
- [ ] Add Redis for distributed WebSocket Pub/Sub (currently in-memory).
- [ ] Integrate Sentry for error tracking.
