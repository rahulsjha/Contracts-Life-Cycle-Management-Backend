from pathlib import Path
from datetime import timedelta
import sys
import os
from urllib.parse import urlparse, parse_qs, unquote
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Load environment variables from this project reliably (do not depend on CWD).
load_dotenv(dotenv_path=BASE_DIR / '.env', override=False)

# Workspace fallback: some dev setups keep a single .env at the monorepo root.
# Load it only to fill missing variables.
_workspace_env = BASE_DIR.parent / '.env'
if _workspace_env.exists():
    load_dotenv(dotenv_path=_workspace_env, override=False)

# Backward-compatible fallback: some setups store secrets in contracts/.env.
# We load it only to fill missing variables (override=False).
_contracts_env = BASE_DIR / 'contracts' / '.env'
if _contracts_env.exists():
    load_dotenv(dotenv_path=_contracts_env, override=False)

# Google OAuth (used by POST /api/auth/google/)
# Normalize env vars so deployments that only set NEXT_PUBLIC_GOOGLE_CLIENT_ID still work server-side.
if not (os.getenv('GOOGLE_CLIENT_ID') or '').strip():
    fallback_client_id = (os.getenv('NEXT_PUBLIC_GOOGLE_CLIENT_ID') or os.getenv('Google_reidirect') or '').strip()
    if fallback_client_id:
        os.environ['GOOGLE_CLIENT_ID'] = fallback_client_id

GOOGLE_CLIENT_ID = (os.getenv('GOOGLE_CLIENT_ID') or '').strip() or None
GOOGLE_CLIENT_IDS = (os.getenv('GOOGLE_CLIENT_IDS') or '').strip()

SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', 'django-insecure-dev-key-12345')

DEBUG = os.getenv('DEBUG', 'False').strip().lower() in ('1', 'true', 'yes', 'y', 'on')

# Bootstrap admin promotion (dev/staging convenience)
#
# When enabled, users whose email matches BOOTSTRAP_ADMIN_EMAILS will be promoted
# to staff (admin) automatically at login/register. Keep disabled in production
# unless you explicitly want this behavior.
ENABLE_BOOTSTRAP_ADMINS = (
    os.getenv('ENABLE_BOOTSTRAP_ADMINS', 'False').strip().lower() in ('1', 'true', 'yes', 'y', 'on')
    or DEBUG
)

_bootstrap_admin_emails_raw = os.getenv('BOOTSTRAP_ADMIN_EMAILS', '').strip()
BOOTSTRAP_ADMIN_EMAILS = {
    e.strip().lower()
    for e in _bootstrap_admin_emails_raw.split(',')
    if e.strip()
}

# Project default bootstrap admin(s) for local/dev usage.
# If you don't want any hardcoded emails, set BOOTSTRAP_ADMIN_EMAILS in env and/or disable ENABLE_BOOTSTRAP_ADMINS.
BOOTSTRAP_ADMIN_EMAILS |= {
    'rahuljha93102@gmail.com',
}

# Supabase API configuration (distinct from Postgres DB settings)
SUPABASE_URL = (os.getenv('SUPABASE_URL') or '').strip() or None
SUPABASE_ANON_KEY = (os.getenv('SUPABASE_ANON_KEY') or '').strip() or None
SUPABASE_KEY = (os.getenv('SUPABASE_KEY') or '').strip() or SUPABASE_ANON_KEY or None

# When enabled, refuse to run in production with placeholder secrets.
SECURITY_STRICT = os.getenv('SECURITY_STRICT', 'False').strip().lower() in ('1', 'true', 'yes', 'y', 'on')

if DEBUG:
    ALLOWED_HOSTS = ['*']
else:
    _hosts = os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1').strip()
    ALLOWED_HOSTS = [h.strip() for h in _hosts.split(',') if h.strip()]
    
    # On Cloud Run, also accept *.run.app and *.workers.dev domains dynamically
    # Django ALLOWED_HOSTS supports: exact match, suffix match (leading dot), and wildcard subdomains
    # Adding suffix match patterns for Cloud Run and Cloudflare Workers
    if not any('*' in h for h in ALLOWED_HOSTS):
        ALLOWED_HOSTS.extend(['.run.app', '.workers.dev'])

if SECURITY_STRICT and (not DEBUG) and SECRET_KEY == 'django-insecure-dev-key-12345':
    raise RuntimeError('DJANGO_SECRET_KEY must be set when SECURITY_STRICT is enabled')

# Check if using SQLite for local development
USE_SQLITE = os.getenv('DB_ENGINE', '').strip().lower() == 'sqlite3'

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    'rest_framework_simplejwt',
    'drf_spectacular',
    'corsheaders',
    'authentication',
    'contracts',
    'workflows',
    'notifications',
    'audit_logs',
    'search',
    'repository',
    'metadata',
    'ocr',
    'redaction',
    'ai',
    'rules',
    'approvals',
    'tenants',
    'calendar_events',
    'reviews',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'clm_backend.middleware.RequestIdMiddleware',
    'clm_backend.middleware.SlowQueryLoggingMiddleware',
    'clm_backend.middleware.TenantIsolationMiddleware',
    'clm_backend.middleware.MetricsMiddleware',
    'clm_backend.middleware.AuditLoggingMiddleware',
    'clm_backend.middleware.PIIProtectionLoggingMiddleware',
    'clm_backend.middleware.SecurityHeadersMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'clm_backend.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'clm_backend.wsgi.application'

# Database configuration (Supabase/PostgreSQL only)
DATABASE_URL = os.getenv('DATABASE_URL', '').strip()
DB_ENGINE = 'django.db.backends.postgresql'
DB_HOST = os.getenv('DB_HOST', '')
DB_PORT = os.getenv('DB_PORT', '5432')

# Supabase pooler guidance:
# - Session pooler is typically port 5432 and has a small fixed pool_size.
# - Transaction pooler is typically port 6543 and is the recommended option for Django.
# This project defaults to transaction mode when using the pooler host, unless explicitly overridden.
#
# Measured 2026-09-22 against aws-1-ap-southeast-2.pooler.supabase.com: BOTH ports
# authenticate with the project credentials and both honour the startup
# `-c statement_timeout=...` below (verified with SHOW statement_timeout -> 2min).
# `idle_in_transaction_session_timeout` is silently dropped by the pooler on both
# ports (comes back 0); that is harmless under transaction pooling, which never
# leaves a transaction idle, but do not rely on it as a safety net.
DB_POOLER_MODE = (os.getenv('DB_POOLER_MODE', '') or '').strip().lower()  # 'transaction' | 'session'
DB_POOLER_TRANSACTION_PORT = os.getenv('DB_POOLER_TRANSACTION_PORT', '6543')
DB_POOLER_SESSION_PORT = os.getenv('DB_POOLER_SESSION_PORT', '5432')

# --- Per-request connection health check -----------------------------------
#
# Django runs `SELECT 1` (postgresql `is_usable()`) once per request whenever a
# *persistent* connection is reused, so it only costs anything when
# CONN_MAX_AGE > 0. It is what stops a connection the pooler reaped while the
# worker was idle from surfacing as a 500 on the next request.
#
# Measured cost on the deployed service (Cloud Run asia-south1 -> Supabase
# pooler ap-southeast-2, ~230ms RTT): that probe is one full round trip, ~230ms
# on EVERY request that touches the database.
#
# This probe is INVISIBLE to query counting: `is_usable()` opens a raw psycopg2
# cursor and never passes through Django's instrumentation, so it shows up in
# neither `connection.queries` nor `CaptureQueriesContext`. /api/auth/me/ counts
# as 2 ORM queries but costs 3 database round trips — do not size this endpoint
# from a query count. Measured end-to-end against the real transaction pooler
# (318ms RTT from the measuring host, 7 samples per arm, repeated twice):
# 955-972ms with the check on versus 655-656ms with it off. The delta is one
# round trip, a third of the endpoint's cost, returning no data.
#
# How much is it actually buying? Measured 2026-09-22 against the transaction
# pooler on :6543 with the same libpq keepalives configured below: a connection
# idled for 60s, 180s and 420s survived all three times and answered in ~330ms.
# Since CONN_MAX_AGE=600 recycles the connection at 600s anyway, the window in
# which this probe can save a request is roughly 420-600s of idleness — narrow.
# That is one trial per duration at one moment in time, though, and it says
# nothing about a pooler restart, a Supabase maintenance event or a network
# blip, which are the scenarios the check actually exists for.
#
# So the default stays True (correctness over speed), and this is a knob rather
# than a decision. Set DB_CONN_HEALTH_CHECKS=false to buy back ~1 RTT per
# request — measured 955-972ms -> 655-656ms on /api/auth/me/ — accepting the
# failure mode: a connection killed server-side while the worker was idle
# produces one OperationalError 500 before the worker reconnects. The libpq
# keepalives below make that socket fail fast but do NOT make Django recover
# from it; Django does not retry. Before flipping it, idle a :6543 connection
# for longer than CONN_MAX_AGE and confirm the behaviour you get.
DB_CONN_HEALTH_CHECKS = (
    os.getenv('DB_CONN_HEALTH_CHECKS', 'true').strip().lower() in ('1', 'true', 'yes', 'y', 'on')
)


def _parse_database_url(database_url: str) -> dict:
    """Parse a Postgres DATABASE_URL into Django DATABASES['default'] keys."""
    parsed = urlparse(database_url)
    scheme = (parsed.scheme or '').lower()
    if scheme not in ('postgres', 'postgresql'):
        raise ValueError('DATABASE_URL must start with postgresql://')

    name = (parsed.path or '').lstrip('/')
    if not name:
        name = 'postgres'

    user = unquote(parsed.username or '')
    password = unquote(parsed.password or '')
    host = parsed.hostname or ''
    port = str(parsed.port or 5432)

    qs = parse_qs(parsed.query or '')
    sslmode = (qs.get('sslmode', [None])[0] or os.getenv('DB_SSLMODE', 'require'))

    # Keep compatibility with Supabase pooler constraints.
    using_pooler = 'pooler.supabase.com' in (host or '')

    # If the pooler is used, prefer transaction mode unless explicitly set.
    # This prevents: "MaxClientsInSessionMode: max clients reached".
    desired_pool_mode = (os.getenv('DB_POOLER_MODE', '') or '').strip().lower()
    if using_pooler and not desired_pool_mode:
        desired_pool_mode = 'transaction'
    if using_pooler and desired_pool_mode == 'transaction' and port == DB_POOLER_SESSION_PORT:
        port = DB_POOLER_TRANSACTION_PORT

    # Supabase pooler requires the user in the form `postgres.<project_ref>`.
    # If a DATABASE_URL is accidentally set to `postgres@...pooler.supabase.com`,
    # authentication will fail (and can trigger the pooler circuit-breaker).
    if using_pooler and (not user or '.' not in user):
        env_user = (os.getenv('DB_USER', '') or '').strip()
        env_password = (os.getenv('DB_PASSWORD', '') or '').strip()
        if env_user and '.' in env_user:
            user = env_user
            if not password and env_password:
                password = env_password
    # NOTE: this is only the *default*. DB_CONN_MAX_AGE always wins, and the
    # deployed service sets it to 600. See the CONN_MAX_AGE commentary below
    # `USING_SUPABASE_POOLER` for why that is correct against a *transaction*
    # pooler and what it costs.
    default_conn_max_age = 0 if using_pooler else 60
    conn_max_age = int(os.getenv('DB_CONN_MAX_AGE', str(default_conn_max_age)))

    return {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': name,
        'USER': user,
        'PASSWORD': password,
        'HOST': host,
        'PORT': port,
        'CONN_MAX_AGE': conn_max_age,
        'CONN_HEALTH_CHECKS': DB_CONN_HEALTH_CHECKS,
        # Required for transaction-mode pooling: named server-side cursors do not
        # survive a pooler that hands you a different backend per transaction.
        'DISABLE_SERVER_SIDE_CURSORS': True,
        'OPTIONS': {
            'sslmode': sslmode,
            'connect_timeout': int(os.getenv('DB_CONNECT_TIMEOUT', '20')),
            'keepalives': 1,
            'keepalives_idle': int(os.getenv('DB_KEEPALIVES_IDLE', '30')),
            'keepalives_interval': int(os.getenv('DB_KEEPALIVES_INTERVAL', '10')),
            'keepalives_count': int(os.getenv('DB_KEEPALIVES_COUNT', '5')),
            'options': os.getenv(
                'DB_PG_OPTIONS',
                '-c statement_timeout=120000 -c idle_in_transaction_session_timeout=120000',
            ),
        },
        'TEST': {
            'NAME': os.getenv('DB_TEST_NAME', 'test_postgres'),
            # Supabase projects commonly rely on extensions (e.g. pgvector/pg_trgm).
            # Running migrations ensures those extensions are created before tables.
            'MIGRATE': os.getenv('DB_TEST_MIGRATE', 'true').strip().lower() in ('1', 'true', 'yes', 'y', 'on'),
        },
    }

# Supabase pooler notes — CONN_MAX_AGE is mode-dependent, and the two modes have
# opposite failure modes. Read this before changing DB_CONN_MAX_AGE.
#
# SESSION mode (port 5432): the pooler pins one real Postgres backend to your
#   client connection for its whole life. A persistent Django connection
#   therefore holds a backend hostage for CONN_MAX_AGE seconds while doing
#   nothing. The session pool is small and its size is compute-tier dependent —
#   read the real number off the Supabase dashboard rather than assuming a
#   default — so instances x gunicorn_workers can blow past it, after which
#   every further connect fails with "MaxClientsInSessionMode: max clients
#   reached". In session mode CONN_MAX_AGE=0 is the safe setting.
#
# TRANSACTION mode (port 6543): the pooler only borrows a real backend for the
#   duration of each transaction. A persistent Django connection consumes a
#   cheap *client* slot, not a Postgres backend, so CONN_MAX_AGE > 0 is safe and
#   is the whole reason to use this mode from a serverless runtime. The budget
#   you are spending is max_client_conn, and the cost is
#   (instances x gunicorn workers x threads-per-worker) client slots held for
#   CONN_MAX_AGE seconds regardless of traffic.
#
# The deployed service runs DB_POOLER_MODE=transaction on :6543 with
# DB_CONN_MAX_AGE=600 — a correct pairing. What makes persistent connections
# worth this much here is distance: the service is in asia-south1 and the pooler
# is in ap-southeast-2, ~230ms apart. Measured 2026-09-22 with 40 sequential
# requests to /health/ (which calls connection.ensure_connection() and nothing
# else): exactly 4 of them — at positions 1, 4, 11 and 23 — took ~1500ms of
# server time, and the other 36 took 39-71ms. Four, because entrypoint.sh runs
# `--workers 4` and each gunicorn worker process holds its own connection;
# containerConcurrency=1 means only one worker can warm per request. After all
# four were warm, no request paid it again. So connection setup is ~1450ms
# (roughly 6 round trips of TCP + TLS + SCRAM) and CONN_MAX_AGE=600 is
# demonstrably working. Dropping it to 0 would put that ~1450ms on every single
# request — this is the 113x-style regression, not a tuning knob.
#
# Note the defaults below are deliberately conservative (0 for any pooler host)
# because they have to be safe for someone who has not established their mode.
# DB_CONN_MAX_AGE overrides them and the deployment sets it.
USING_SUPABASE_POOLER = 'pooler.supabase.com' in (DB_HOST or '')
DEFAULT_CONN_MAX_AGE = 0 if USING_SUPABASE_POOLER else 60


# If we are using Supabase pooler and the port is still set to the session pooler port, automatically
# flip to transaction pooler port unless the user explicitly requested session mode.
if USING_SUPABASE_POOLER:
    _mode = DB_POOLER_MODE or 'transaction'
    if _mode == 'transaction' and str(DB_PORT) == DB_POOLER_SESSION_PORT:
        DB_PORT = DB_POOLER_TRANSACTION_PORT

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.getenv('DB_NAME', 'postgres'),
        'USER': os.getenv('DB_USER', ''),
        'PASSWORD': os.getenv('DB_PASSWORD', ''),
        'HOST': DB_HOST,
        'PORT': DB_PORT,
        # See the mode-dependent commentary above: 0 is only the right default in
        # SESSION mode. Under the transaction pooler the deployment sets 600.
        'CONN_MAX_AGE': int(os.getenv('DB_CONN_MAX_AGE', str(DEFAULT_CONN_MAX_AGE))),
        # One `SELECT 1` per request on a reused persistent connection.
        # Costs a full RTT (~230ms on the deployed topology); see
        # DB_CONN_HEALTH_CHECKS above for the trade-off before turning it off.
        'CONN_HEALTH_CHECKS': DB_CONN_HEALTH_CHECKS,
        # Required for transaction-mode pooling: named server-side cursors do not
        # survive a pooler that hands you a different backend per transaction.
        'DISABLE_SERVER_SIDE_CURSORS': True,
        'OPTIONS': {
            'sslmode': os.getenv('DB_SSLMODE', 'require'),
            # psycopg2/libpq connect timeout (seconds)
            'connect_timeout': int(os.getenv('DB_CONNECT_TIMEOUT', '20')),
            # libpq keepalives
            'keepalives': 1,
            'keepalives_idle': int(os.getenv('DB_KEEPALIVES_IDLE', '30')),
            'keepalives_interval': int(os.getenv('DB_KEEPALIVES_INTERVAL', '10')),
            'keepalives_count': int(os.getenv('DB_KEEPALIVES_COUNT', '5')),
            # Server-side timeouts (ms)
            'options': os.getenv('DB_PG_OPTIONS', '-c statement_timeout=120000 -c idle_in_transaction_session_timeout=120000'),
        },
        'TEST': {
            # Use a stable Supabase test DB name; run tests with --keepdb.
            'NAME': os.getenv('DB_TEST_NAME', 'test_postgres'),
            # Default to running migrations so extensions required by models (pgvector/pg_trgm)
            # are available during test database creation.
            'MIGRATE': os.getenv('DB_TEST_MIGRATE', 'true').strip().lower() in ('1', 'true', 'yes', 'y', 'on'),
        },
    }
}

# Guard rail for the one combination that can take the service down.
#
# SESSION mode pins a real Postgres backend for the life of each client
# connection, and Supabase's session pool is small. Persistent Django
# connections in that mode consume the pool and every later connect fails with
# "MaxClientsInSessionMode: max clients reached" — a hard outage, not a slowdown.
# It is easy to arrive at by accident: set DB_POOLER_MODE=session to pick the
# 5432 port while DB_CONN_MAX_AGE is still carrying a value tuned for
# transaction mode. Warn loudly rather than fail, because a small pool may still
# be adequate for a single instance and this must not break local development.
if USING_SUPABASE_POOLER and DB_POOLER_MODE == 'session':
    _session_conn_max_age = int(os.getenv('DB_CONN_MAX_AGE', str(DEFAULT_CONN_MAX_AGE)))
    if _session_conn_max_age > 0:
        import warnings

        warnings.warn(
            'DB_POOLER_MODE=session with DB_CONN_MAX_AGE=%s: each worker will hold a '
            'Supabase session-pool slot for %ss whether or not it is serving traffic. '
            'Budget is (instances x gunicorn workers x threads) against the session '
            'pool_size shown on the Supabase dashboard; exceeding it fails every new '
            'connection with MaxClientsInSessionMode. Use the transaction pooler '
            '(DB_POOLER_MODE=transaction, port %s) for persistent connections, or set '
            'DB_CONN_MAX_AGE=0.' % (
                _session_conn_max_age, _session_conn_max_age, DB_POOLER_TRANSACTION_PORT,
            ),
            RuntimeWarning,
            stacklevel=2,
        )

USE_REMOTE_DB = os.getenv('USE_REMOTE_DB', '').strip().lower() in ('1', 'true', 'yes', 'y', 'on')
USE_LOCAL_SQLITE = not USE_REMOTE_DB

if USE_LOCAL_SQLITE:
    DATABASES['default'] = {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'db.sqlite3',
    }
elif DATABASE_URL:
    DATABASES['default'] = _parse_database_url(DATABASE_URL)

# Tests against Supabase should not keep long-lived connections open.
# Persistent connections can prevent the test database from being dropped.
if any(arg == 'test' for arg in sys.argv):
    try:
        DATABASES['default']['CONN_MAX_AGE'] = 0
    except Exception:
        pass

    # Supabase environments can keep background/pooled connections open.
    # Dropping the test DB can become flaky; keepdb avoids noisy failures.
    TEST_RUNNER = 'clm_backend.test_runner.SupabaseKeepdbTestRunner'

def _is_supabase_db_host(host: str) -> bool:
    h = (host or '').strip().lower()
    if not h:
        return False
    return h.endswith('.supabase.co') or h.endswith('.supabase.com') or 'pooler.supabase.com' in h


# Enforce "Supabase-only" DB connectivity on the remote database path.
# Local debug runs are allowed to use SQLite so the project can start without
# requiring Supabase credentials or network access.
SUPABASE_ONLY = os.getenv('SUPABASE_ONLY', 'True').strip().lower() in ('1', 'true', 'yes', 'y', 'on')
if SUPABASE_ONLY and not USE_LOCAL_SQLITE:
    _db = DATABASES.get('default', {})
    _engine = (_db.get('ENGINE') or '').strip().lower()
    _host = (_db.get('HOST') or '').strip()
    _sslmode = ((_db.get('OPTIONS') or {}).get('sslmode') or '').strip().lower()

    if _engine and _engine != 'django.db.backends.postgresql':
        raise RuntimeError('SUPABASE_ONLY is enabled but DATABASE engine is not PostgreSQL')
    if not _is_supabase_db_host(_host):
        raise RuntimeError(
            'SUPABASE_ONLY is enabled but DB host is not a Supabase host. '
            'Set DB_HOST to your Supabase host (e.g. db.<ref>.supabase.co) or pooler (..pooler.supabase.com).'
        )
    if _sslmode and _sslmode not in ('require', 'verify-ca', 'verify-full'):
        raise RuntimeError('SUPABASE_ONLY is enabled but DB sslmode is not secure (expected require/verify-*)')

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'

STATIC_ROOT = BASE_DIR / 'staticfiles'

STATICFILES_DIRS = [
    BASE_DIR / 'static',
]

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

AUTH_USER_MODEL = 'authentication.User'

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'authentication.jwt_auth.StatelessJWTAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_SCHEMA_CLASS': 'clm_backend.schema.FeatureAutoSchema',
    'DEFAULT_THROTTLE_CLASSES': [] if (
        DEBUG and os.getenv('DISABLE_THROTTLING_IN_DEBUG', 'True').strip().lower() in ('1', 'true', 'yes', 'y', 'on')
    ) else [
        'clm_backend.throttling.TenantUserRateThrottle',
        'clm_backend.throttling.SafeAnonRateThrottle',
        'clm_backend.throttling.SafeScopedRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        # Applies to AnonRateThrottle
        'anon': os.getenv('THROTTLE_ANON', '60/min'),
        # Applies to TenantUserRateThrottle
        'tenant_user': os.getenv('THROTTLE_TENANT_USER', '600/min'),
        # Scoped throttles (set `throttle_scope = ...` on views)
        'auth': os.getenv('THROTTLE_AUTH', '10/min'),
        'ai': os.getenv('THROTTLE_AI', '30/min'),
        'uploads': os.getenv('THROTTLE_UPLOADS', '20/min'),
        'firma': os.getenv('THROTTLE_FIRMA', '120/min'),
    },
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 50,
}

# Local development convenience: when DEBUG is enabled and no DATABASE_URL is
# provided, use a lightweight SQLite database so migrations and the dev server
# can run without requiring an external Supabase/Postgres instance.
if DEBUG and not DATABASE_URL:
    DATABASES['default'] = {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': str(BASE_DIR / 'db.sqlite3'),
    }

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(hours=24),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'UPDATE_LAST_LOGIN': True,
    'ALGORITHM': 'HS256',
    'SIGNING_KEY': SECRET_KEY,
    'AUTH_HEADER_TYPES': ('Bearer',),
    'AUTH_HEADER_NAME': 'HTTP_AUTHORIZATION',
    'USER_ID_FIELD': 'user_id',
    'USER_ID_CLAIM': 'user_id',
}

# OpenAPI / Swagger (drf-spectacular)
SPECTACULAR_SETTINGS = {
    'TITLE': os.getenv('OPENAPI_TITLE', 'CLM Backend API'),
    'DESCRIPTION': os.getenv(
        'OPENAPI_DESCRIPTION',
        'Contract lifecycle management backend (Django REST Framework).'
    ),
    'VERSION': os.getenv('OPENAPI_VERSION', '1.0.0'),
    # Expose Bearer auth in Swagger UI.
    'SECURITY': [{'bearerAuth': []}],
    'COMPONENT_SPLIT_REQUEST': True,
    'SERVE_INCLUDE_SCHEMA': False,
    'COMPONENTS': {
        'securitySchemes': {
            'bearerAuth': {
                'type': 'http',
                'scheme': 'bearer',
                'bearerFormat': 'JWT',
            }
        }
    },
    # Makes Swagger UI less frustrating during manual testing.
    'SWAGGER_UI_SETTINGS': {
        'persistAuthorization': True,
    },
}

# Cloudflare R2 settings (used by authentication.r2_service.R2StorageService)
R2_ACCOUNT_ID = os.getenv('R2_ACCOUNT_ID', '')
R2_ACCESS_KEY_ID = os.getenv('R2_ACCESS_KEY_ID', '')
R2_SECRET_ACCESS_KEY = os.getenv('R2_SECRET_ACCESS_KEY', '')
R2_BUCKET_NAME = os.getenv('R2_BUCKET_NAME', '')
R2_ENDPOINT_URL = os.getenv('R2_ENDPOINT_URL', '')
R2_CONNECT_TIMEOUT = int(os.getenv('R2_CONNECT_TIMEOUT', '5'))
R2_READ_TIMEOUT = int(os.getenv('R2_READ_TIMEOUT', '30'))

if not R2_ENDPOINT_URL and R2_ACCOUNT_ID:
    R2_ENDPOINT_URL = f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com"

R2_PUBLIC_URL = os.getenv('R2_PUBLIC_URL', '')

# Allow CORS from all origins if CORS_ALLOW_ALL is set
_allow_cors_all = os.getenv('CORS_ALLOW_ALL', 'False').strip().lower() in ('1', 'true', 'yes', 'y', 'on')

if _allow_cors_all:
    CORS_ALLOW_ALL_ORIGINS = True
    CORS_ALLOWED_ORIGINS = []
else:
    CORS_ALLOW_ALL_ORIGINS = False
    CORS_ALLOWED_ORIGINS = [
        # Local Development
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
        "http://localhost:4000",
        "http://127.0.0.1:4000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "https://lawflow-267708864896.asia-south1.run.app",
        "https://verdant-douhua-1148be.netlify.app",
        "http://127.0.0.1:8000",
        "https://lawflow.lawflow-dev.workers.dev",
        "http://localhost",
        "http://127.0.0.1",
    ]


def _normalize_cors_origin(origin: str) -> str | None:
    """Normalize an origin to scheme://host[:port] (no path/query/fragment).

    django-cors-headers rejects origins that include paths.
    """

    raw = (origin or '').strip()
    if not raw:
        return None

    # If it's a full URL, reduce to origin.
    try:
        parsed = urlparse(raw)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    except Exception:
        pass

    # Fallback: keep string but strip trailing slashes.
    return raw.rstrip('/') or None


# Normalize hard-coded origins (defensive; avoids accidental paths).
# Skip normalization if CORS allows all origins
if not CORS_ALLOW_ALL_ORIGINS:
    _normalized = []
    for _o in CORS_ALLOWED_ORIGINS:
        _n = _normalize_cors_origin(_o)
        if _n and _n not in _normalized:
            _normalized.append(_n)
    CORS_ALLOWED_ORIGINS = _normalized

    _cors_extra = os.getenv('CORS_ALLOWED_ORIGINS_EXTRA', '').strip()
    if _cors_extra:
        for _origin in [o.strip() for o in _cors_extra.split(',') if o.strip()]:
            _normalized_origin = _normalize_cors_origin(_origin)
            if _normalized_origin and _normalized_origin not in CORS_ALLOWED_ORIGINS:
                CORS_ALLOWED_ORIGINS.append(_normalized_origin)


CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_METHODS = ['DELETE', 'GET', 'OPTIONS', 'PATCH', 'POST', 'PUT']
CORS_ALLOW_HEADERS = [
    'accept',
    'accept-encoding',
    'authorization',
    'baggage',
    'content-type',
    'dnt',
    'origin',
    'sentry-trace',
    'user-agent',
    'x-csrftoken',
    'x-requested-with',
    'x-api-key',
    'x-device-id',
    'x-tenant-id',
    'x-tenant',
]

# Note: CORS_ALLOW_ALL_ORIGINS is set above based on CORS_ALLOW_ALL env var

GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '')
VOYAGE_API_KEY = os.getenv('VOYAGE_API_KEY', '')
VOYAGE_CONTEXT = os.getenv('VOYAGE_CONTEXT', '')

# Use gemini-2.5-flash instead of 2.0-flash to avoid quota issues
GEMINI_REVIEW_MODEL = os.getenv('GEMINI_REVIEW_MODEL', 'gemini-2.5-flash') 
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

SECURE_SSL_REDIRECT = os.getenv('SECURE_SSL_REDIRECT', 'False').strip().lower() in ('1', 'true', 'yes', 'y', 'on')
SESSION_COOKIE_SECURE = os.getenv('SESSION_COOKIE_SECURE', 'False').strip().lower() in ('1', 'true', 'yes', 'y', 'on')
CSRF_COOKIE_SECURE = os.getenv('CSRF_COOKIE_SECURE', 'False').strip().lower() in ('1', 'true', 'yes', 'y', 'on')
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = os.getenv('SECURE_REFERRER_POLICY', 'same-origin')

SECURE_HSTS_SECONDS = int(os.getenv('SECURE_HSTS_SECONDS', '0' if DEBUG else '31536000'))
SECURE_HSTS_INCLUDE_SUBDOMAINS = os.getenv('SECURE_HSTS_INCLUDE_SUBDOMAINS', 'True').strip().lower() in ('1', 'true', 'yes', 'y', 'on')
SECURE_HSTS_PRELOAD = os.getenv('SECURE_HSTS_PRELOAD', 'True').strip().lower() in ('1', 'true', 'yes', 'y', 'on')

_csrf_trusted = os.getenv('CSRF_TRUSTED_ORIGINS', '').strip()
if _csrf_trusted:
    CSRF_TRUSTED_ORIGINS = [o.strip() for o in _csrf_trusted.split(',') if o.strip()]

# ---------------------------------------------------------------------------
# Cache (used by DRF throttling) — Redis recommended in production
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# DB bottleneck visibility
# ---------------------------------------------------------------------------

# Logs any individual DB query slower than this threshold (milliseconds).
# Use in staging/load-test runs, not as a permanent production default.
DB_SLOW_QUERY_MS = int(os.getenv('DB_SLOW_QUERY_MS', '0') or '0')

def _cache_file_dir() -> str:
    """Absolute directory for FileBasedCache.

    Django's `caches.W003` check rejects a relative LOCATION. '/tmp/clm-cache'
    is already absolute on the Cloud Run container and resolves to itself there;
    this only changes the value on a developer machine where '/tmp' is not a
    root path (Windows), so `manage.py check` is clean everywhere.
    """
    return os.path.abspath(os.getenv('CACHE_FILE_DIR', '/tmp/clm-cache'))


def _resolve_redis_url() -> str:
    """Find a Redis DSN across the spellings this project has used.

    `REDDIS_URL` (two D's) exists in at least one .env and was never read by
    anything, and its value there is a shell command
    (`redis-cli -u redis://...`) rather than a DSN. Accept both spellings and
    unwrap a `redis-cli [-u] <url>` prefix so a cache that someone believed was
    configured is either actually used or visibly absent — not silently ignored.
    """
    for name in ('REDIS_URL', 'CACHE_REDIS_URL', 'REDDIS_URL'):
        raw = (os.getenv(name, '') or '').strip().strip('"').strip("'")
        if not raw:
            continue
        if raw.startswith('redis-cli'):
            for tok in raw.split():
                if tok.startswith(('redis://', 'rediss://', 'unix://')):
                    raw = tok
                    break
            else:
                continue
        if raw.startswith(('redis://', 'rediss://', 'unix://')):
            return raw
    return ''


REDIS_URL = _resolve_redis_url()
# Prefer in-memory cache during local DEBUG runs unless explicitly overridden.
CACHE_BACKEND = (os.getenv('CACHE_BACKEND', 'locmem' if DEBUG else 'redis') or '').strip().lower()

# The test suite must never depend on a cache that outlives the process or is
# shared with another run. This is what already happens today (DEBUG=True in the
# local .env resolves CACHE_BACKEND to 'locmem'); pinning it makes the test path
# independent of whatever DEBUG/CACHE_BACKEND happen to be set to.
if any(arg == 'test' for arg in sys.argv):
    CACHE_BACKEND = 'locmem'

if CACHE_BACKEND == 'redis' and REDIS_URL:
    # Timeouts are load-bearing, not tuning. Every caller in this codebase wraps
    # cache.get() in `try/except` and treats a failure as a miss, but a *hung*
    # socket never raises: with redis-py's defaults (no socket timeout) an
    # unreachable or blackholed Redis makes each cache.get() block until the OS
    # gives up, turning the cache into a latency amplifier instead of a fallback.
    # A cache lookup that cannot beat the ~230ms database round trip it exists to
    # avoid is worthless, so fail fast and let the caller's except branch run.
    _redis_connect_timeout = float(os.getenv('CACHE_REDIS_CONNECT_TIMEOUT', '1.0'))
    _redis_socket_timeout = float(os.getenv('CACHE_REDIS_SOCKET_TIMEOUT', '1.0'))
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': REDIS_URL,
            'TIMEOUT': int(os.getenv('CACHE_DEFAULT_TIMEOUT', '300')),
            # A shared Redis is shared with every other environment pointed at
            # it. KEY_PREFIX keeps staging from serving production's cached
            # tenant payloads, and VERSION gives a way to invalidate the whole
            # namespace on a deploy that changes a payload shape.
            'KEY_PREFIX': os.getenv('CACHE_KEY_PREFIX', 'clm').strip(),
            'VERSION': int(os.getenv('CACHE_VERSION', '1')),
            'OPTIONS': {
                # Passed through to redis.ConnectionPool.from_url().
                'socket_connect_timeout': _redis_connect_timeout,
                'socket_timeout': _redis_socket_timeout,
                'socket_keepalive': True,
                # Re-validate a pooled connection that has been idle; managed
                # Redis providers drop idle clients.
                'health_check_interval': int(os.getenv('CACHE_REDIS_HEALTH_CHECK_INTERVAL', '30')),
            },
        }
    }
elif CACHE_BACKEND == 'redis' and not REDIS_URL:
    # Asked for Redis, no DSN resolved. Falling through to LocMemCache here
    # would give a per-process cache that looks like it works in dev and then
    # quietly does nothing useful behind 4 gunicorn workers. Use the file cache,
    # which is at least shared across the workers of one container.
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.filebased.FileBasedCache',
            'LOCATION': _cache_file_dir(),
            'TIMEOUT': int(os.getenv('CACHE_DEFAULT_TIMEOUT', '300')),
            'OPTIONS': {'MAX_ENTRIES': int(os.getenv('CACHE_MAX_ENTRIES', '1000'))},
        }
    }
elif CACHE_BACKEND == 'filebased':
    # Shared across the gunicorn worker processes of ONE container, and nothing
    # wider. On Cloud Run the default location is a tmpfs (RAM-backed), so this
    # is a shared in-memory cache rather than real disk I/O.
    #
    # What it buys, honestly, on the current deployment (containerConcurrency=1,
    # minScale=1, maxScale=10, 4 gunicorn workers):
    #  - Within one instance it works, and it is strictly better than LocMemCache
    #    below, which is per-process: with `--workers 4` a LocMem value cached by
    #    one worker is invisible to the other three. The observed
    #    /api/v1/approvals/ pattern of 3.58s -> 0.58s -> 0.58s is this cache
    #    doing its job across workers.
    #  - Across instances it does nothing. Each of up to 10 instances keeps its
    #    own copy, so a 5-minute TTL is recomputed up to 10 times per period, and
    #    every scale-down throws its entries away. Worst-case miss rate rises
    #    with the instance count exactly when load is highest.
    #  - It cannot be invalidated. A write on instance A leaves instance B
    #    serving a stale dashboard for the rest of the TTL, with no way to purge.
    #
    # It earns its keep as a floor, but a single shared Redis in the SERVICE's
    # own region turns a ~230ms cross-region database round trip into a ~2ms
    # local one, makes the hit rate independent of instance count, and makes
    # invalidation possible. Set CACHE_BACKEND=redis + REDIS_URL to switch.
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.filebased.FileBasedCache',
            'LOCATION': _cache_file_dir(),
            'TIMEOUT': int(os.getenv('CACHE_DEFAULT_TIMEOUT', '300')),
            'OPTIONS': {'MAX_ENTRIES': int(os.getenv('CACHE_MAX_ENTRIES', '1000'))},
        }
    }
else:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'clm-backend',
        }
    }

# Email Configuration - Google SMTP with App Password
EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
EMAIL_HOST = 'smtp.gmail.com'
EMAIL_PORT = 587
EMAIL_USE_TLS = True
EMAIL_HOST_USER = os.getenv('GMAIL', '')
EMAIL_HOST_PASSWORD = os.getenv('APP_PASSWORD', '')
DEFAULT_FROM_EMAIL = os.getenv('DEFAULT_FROM_EMAIL', EMAIL_HOST_USER)
SERVER_EMAIL = os.getenv('SERVER_EMAIL', EMAIL_HOST_USER)

if SECURITY_STRICT and (not DEBUG) and (not EMAIL_HOST_USER or not EMAIL_HOST_PASSWORD):
    raise RuntimeError('Email credentials must be set when SECURITY_STRICT is enabled')

# Frontend base URL (used for emails and signer magic links)
FRONTEND_BASE_URL = (os.getenv('FRONTEND_BASE_URL') or os.getenv('APP_URL') or 'http://localhost:3000').strip().rstrip('/')

# Celery Configuration
CELERY_BROKER_URL = os.getenv('CELERY_BROKER_URL', 'redis://localhost:6379/0')
CELERY_RESULT_BACKEND = os.getenv('CELERY_RESULT_BACKEND', 'redis://localhost:6379/0')
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = 'UTC'
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 30 * 60  # 30 minutes max
CELERY_TASK_SOFT_TIME_LIMIT = 25 * 60  # 25 minutes soft limit
