import os
import environ
from pathlib import Path
from datetime import timedelta
import sys
from celery.schedules import crontab

# Base directory
BASE_DIR = Path(__file__).resolve().parent.parent

# Initialise environ
env = environ.Env(
    # default types + values
    DEBUG=(bool, False)
)

# Read .env file (optional if using system env)
environ.Env.read_env(os.path.join(BASE_DIR, ".env"))

if os.name == 'posix':  # Linux / macOS
    VENV_BASE = os.environ.get("VIRTUAL_ENV", "/opt/venv")
    PY_VERSION = f"python{sys.version_info.major}.{sys.version_info.minor}"

    OS_GEO_PATH = os.path.join(VENV_BASE, "lib", PY_VERSION, "site-packages", "osgeo")
    PROJ_PATH = os.path.join(OS_GEO_PATH, "data", "proj")

    os.environ["PATH"] = OS_GEO_PATH + ":" + os.environ.get("PATH", "")
    os.environ["PROJ_LIB"] = PROJ_PATH

# SECURITY
SECRET_KEY = env("SECRET_KEY")
DEBUG = env("DEBUG")
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=[])

# APPS
# ------------------------------------------------------------------------------
DJANGO_APPS = [
    "daphne",
    "channels",
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.gis',
]

THIRD_PARTY_APPS = [
    # "allauth",
    # "allauth.account",
    # "allauth.mfa",
    # "allauth.socialaccount",
    # "django_celery_beat",
    # "rest_framework.authtoken",
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_gis',
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    'corsheaders',
    "anymail",
    "phonenumber_field",
]

LOCAL_APPS = [
    'accounts',
    'addresses',
    'business_api',
    'menu',
    'driver_api',
    'notifications',
    'authflow',
    'ratings',
    'coupons_discount',
    'referrals',
    'payments',
    'support_center',
    'admin_api',
    'customer_api',
    'points',
    'image',
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    "whitenoise.middleware.WhiteNoiseMiddleware",
    'django.contrib.sessions.middleware.SessionMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

# Time
MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    "DEFAULT_SCHEMA_CLASS": "core.schema.OvenaAutoSchema",
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=30),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=30),
    "AUTH_HEADER_TYPES": ("Bearer",),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
}

CUSTOM_TOKEN_LIFETIME = 30*DAY # 30 days like the refreshtoken

CORS_ALLOW_ALL_ORIGINS = True
CORS_ALLOW_CREDENTIALS = True

# CACHES
REDIS_URL = env("REDIS_URL")
CACHES = {
    "default": env.cache("CACHE_URL", default="locmemcache://")
}
FEATURE_CACHE_BACKEND = "redis" # auto# redis# cache
FEATURE_REDIS_URL = env(
    "FEATURE_REDIS_URL",
    default=None,
)
FEATURE_EXPIRATION = 3*HOUR

# opt (sms)
TERMII_API_KEY = env("TERMII_API_KEY")
TERMII_BASE_URL = env("TERMII_BASE_URL")
TERMII_SENDER_ID = env("TERMII_SENDER_ID")
OTP_CODE_LENGTH = env.int("OTP_CODE_LENGTH", default=6)
MAX_OTP_SENDS = 3
RATE_LIMIT_WINDOW = 10 * MINUTE
OTP_EXPIRY = 5 * MINUTE
OTP_MOCK_SMS = env.bool("OTP_MOCK_SMS", default=False)

DEFAULT_PAYMENT_EMAIL= env("DEFAULT_EMAIL")

BRANCH_CONFIRMATION_TIMEOUT = 300  # minutes
PAYMENT_TIMEOUT = 300  # minutes

# Payment Providers
PAYSTACK_SECRET_KEY = env("PAYSTACK_SECRET_KEY", default="") # correct change later
PAYSTACK_PUBLIC_KEY = env("PAYSTACK_PUBLIC_KEY", default="")
PAYSTACK_CALLBACK_URL = env(
    "PAYSTACK_CALLBACK_URL",
    default="https://ovena-backend-production.up.railway.app/api/payments/paystack/callback/",
)
PAYSTACK_WEBHOOK_URL = env(
    "PAYSTACK_WEBHOOK_URL",
    default="https://ovena-backend-production.up.railway.app/api/webhooks/paystack/",
)

KORAPAY_SECRET_KEY = env("KORAPAY_SECRET_KEY", default="")
KORAPAY_PUBLIC_KEY = env("KORAPAY_PUBLIC_KEY", default="")
KORAPAY_ENCRYPTION_KEY = env("KORAPAY_ENCRYPTION_KEY", default="")
KORAPAY_BASE_URL = env("KORAPAY_BASE_URL", default="https://api.korapay.com/merchant/api/v1")
KORAPAY_CALLBACK_URL = env(
    "KORAPAY_CALLBACK_URL",
    default="https://ovena-backend-production.up.railway.app/api/payments/korapay/callback/",
)
# Optional per-transaction override; leave blank to use the Webhook URL set in Korapay Dashboard
KORAPAY_WEBHOOK_URL = env("KORAPAY_WEBHOOK_URL", default="")
# "single" loops individual /transactions/disburse calls; "normal" uses /transactions/disburse/bulk
KORAPAY_BATCH_STRATEGY = env("KORAPAY_BATCH_STRATEGY", default="single").strip().lower()

# Default provider routing (can be overridden at runtime via PlatformConfig)
PAYMENT_CHECKOUT_PROVIDER = env("PAYMENT_CHECKOUT_PROVIDER", default="paystack")
PAYMENT_PAYOUT_PROVIDER = env("PAYMENT_PAYOUT_PROVIDER", default="paystack")
# Default withdrawal execution strategy: "realtime" or "batch"
PAYMENTS_PAYOUT_STRATEGY_DEFAULT = env("PAYMENTS_PAYOUT_STRATEGY_DEFAULT", default="realtime").strip().lower()
PAYMENTS_STALE_WITHDRAWAL_HOURS = env.int("PAYMENTS_STALE_WITHDRAWAL_HOURS", default=6)

LEDGER_HASH_SALT    = env("LEDGER_HASH_SALT") # all of these failed even with no salt

MIN_WITHDRAWAL_DRIVER   = 100000   # ₦1,000 in kobo # same here
MIN_WITHDRAWAL_BUSINESS = 200000   # ₦2,000 in kobo
MIN_WITHDRAWAL_REFERRAL = 50000    # ₦500 in kobo

DRIVER_SEARCH_RADIUS_KM = [5, 10, 15]
DRIVER_LOCATION_STALE_THRESHOLD = 60*60#60 # seconds

MAX_DRIVERS_TO_NOTIFY = 5
DRIVER_ACCEPTANCE_TIMEOUT = MINUTE # 60 seconds
DRIVER_RETRY_DELAY = MINUTE/2 #* 2 # (2 minutes)
MAX_RETRIES = 10

# notifications
FIREBASE_CREDENTIALS_PATH = env("FIREBASE_CREDENTIALS_PATH", default=None)
FIREBASE_CREDENTIALS_JSON = env("FIREBASE_CREDENTIALS_JSON", default=None)

# OAuth provider config placeholders
OAUTH_PROVIDERS = {
    "google": {
        "CLIENT_ID": env('GOOGLE_CLIENT_ID'),
        "CLIENT_SECRET": env('GOOGLE_CLIENT_SECRET'),
        "TOKEN_ENDPOINT": "https://oauth2.googleapis.com/token",
        "USERINFO_ENDPOINT": "https://openidconnect.googleapis.com/v1/userinfo",
        "REDIRECT_URI": env('GOOGLE_REDIRECT_URI'), # mobile redirect if used
    },
    "apple": {
        # "CLIENT_ID": "com.your.app.bundle-id",
        
        # # For Apple you must build a client secret (JWT signed with your Apple key)
        # "CLIENT_SECRET": "<GENERATED_APPLE_CLIENT_SECRET_JWT>",
        # "REDIRECT_URI": "com.yourapp:/oauth2redirect/apple",
        "APPLE_ISSUER": "https://appleid.apple.com",
        "APPLE_JWKS_URL": "https://appleid.apple.com/auth/keys",
        "APPLE_AUDIENCE": env('APPLE_AUDIENCE', default=""),
        "APPLE_JWKS_CACHE_TTL": 60 * 60,
    }
}

# Channels configuration
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            # "hosts": [REDIS_URL],
            "hosts": [{
                "address": REDIS_URL,
                "health_check_interval": MINUTE/2,
                # new
                "socket_connect_timeout": 10,
                "socket_timeout": 20,
                "retry_on_timeout": True,
            }],
            "capacity": 1500,
            "expiry": MINUTE,
            "prefix": "ws",
            "group_expiry": DAY,
        },
    },
}

# Session engine for WebSocket auth
SESSION_ENGINE = 'django.contrib.sessions.backends.cache'
SESSION_CACHE_ALIAS = 'default'


# Order matters — tries left to right, falls back on failure
ROUTING_BACKENDS = env.list("ROUTING_BACKENDS", default=['ors',])

# Backend credentials — only need the ones you're using
ORS_BASE_URL = env("ORS_BASE_URL", default="http://ors:8082/ors")
ORS_API_KEY = env("ORS_API_KEY", default="")
MAPBOX_ACCESS_TOKEN = env("MAPBOX_ACCESS_TOKEN", default="")
GOOGLE_MAPS_API_KEY = env("GOOGLE_MAPS_API_KEY", default="")

# Verification
DOJAH_APP_ID     = env("DOJAH_APP_ID", default="")
DOJAH_SECRET_KEY = env("DOJAH_SECRET_KEY", default="")

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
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

ASGI_APPLICATION = "core.asgi.application"

ROOT_URLCONF = 'core.urls'
WSGI_APPLICATION = 'core.wsgi.application'
AUTH_USER_MODEL = "accounts.User"


CELERY_BROKER_URL = f"{REDIS_URL}/2"
CELERY_RESULT_BACKEND = f"{REDIS_URL}/3"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = "UTC"
# Explicitly import nested task modules that app.autodiscover_tasks() skips
CELERY_IMPORTS = (
    "payments.payouts.tasks",
    "customer_api.home.tasks",
)
CELERY_BEAT_SCHEDULE = {
    "execute-batch-payouts-daily": {
        "task": "payments.payouts.execute_batch",
        "schedule": crontab(hour=23, minute=0),  # 23:00 UTC (00:00 WAT)
    },
    "retry-pending-withdrawals": {
        "task": "payments.payouts.retry_pending_withdrawals",
        "schedule": 60 * 15,  # every 15 minutes
    },
    "reconcile-stale-processing-withdrawals": {
        "task": "payments.payouts.reconcile_stale_processing_withdrawals",
        "schedule": 60 * 60,  # hourly
    },
    "cleanup-stale-pending-uploads-daily": {
        "task": "image.tasks.cleanup_stale_pending_uploads",
        "schedule": 60 * 60 * 24,  # daily
    },
    "purge-expired-support-attachments-daily": {
        "task": "image.tasks.purge_expired_support_attachments",
        "schedule": 60 * 60 * 24,  # daily
    },
}

WEBSOCKET_URL = env("WEBSOCKET_URL", default="ws://localhost:8000")

# monitoring
ENABLE_METRICS = env("ENABLE_METRICS", cast=bool, default=False)

if ENABLE_METRICS:
    INSTALLED_APPS += ["django_prometheus"]
    MIDDLEWARE = (
        ["django_prometheus.middleware.PrometheusBeforeMiddleware"]
        + MIDDLEWARE
        + ["django_prometheus.middleware.PrometheusAfterMiddleware"]
    )


# Aws
CLOUD_ACCESS_KEY_ID = env("CLOUD_ACCESS_KEY_ID")
CLOUD_SECRET_ACCESS_KEY = env("CLOUD_SECRET_ACCESS_KEY")
CLOUD_S3_REGION_NAME = env("DJANGO_CLOUD_S3_REGION_NAME", default=None)
CLOUD_ACCOUNT_ID = env("CLOUD_ACCOUNT_ID", default=None)

CLOUD_PUBLIC_BUCKET_NAME = env("DJANGO_CLOUD_PUBLIC_BUCKET_NAME")
CLOUD_PRIVATE_BUCKET_NAME = env("DJANGO_CLOUD_PRIVATE_BUCKET_NAME")

CLOUD_PUBLIC_CUSTOM_DOMAIN = env("DJANGO_CLOUD_PUBLIC_CUSTOM_DOMAIN")  # e.g. cdn.example.com
CLOUD_PRIVATE_CUSTOM_DOMAIN = env("DJANGO_CLOUD_PRIVATE_CUSTOM_DOMAIN", default=None)  # optional, often none

PUBLIC_DOMAIN = CLOUD_PUBLIC_CUSTOM_DOMAIN or f"{CLOUD_ACCOUNT_ID}.r2.cloudflarestorage.com"

_CLOUD_EXPIRY = 60 * 60 * 24 * 7
AWS_S3_OBJECT_PARAMETERS  = {
    "CacheControl": f"max-age={_CLOUD_EXPIRY}, s-maxage={_CLOUD_EXPIRY}",
}
# "CacheControl": f"max-age={_AWS_EXPIRY}, s-maxage={_AWS_EXPIRY}, must-revalidate",


# django-storages / boto3 expected names
AWS_ACCESS_KEY_ID = CLOUD_ACCESS_KEY_ID
AWS_SECRET_ACCESS_KEY = CLOUD_SECRET_ACCESS_KEY

# R2 specifics
AWS_S3_REGION_NAME = "auto"
AWS_S3_SIGNATURE_VERSION = "s3v4"
AWS_DEFAULT_ACL = None

AWS_S3_ENDPOINT_URL = (
    f"https://{CLOUD_ACCOUNT_ID}.r2.cloudflarestorage.com"
)

AWS_S3_MAX_MEMORY_SIZE = env.int(
    "DJANGO_AWS_S3_MAX_MEMORY_SIZE",
    default=25_000_000,  # 100MB
)

# storage
STORAGES = {
    # keep static in container (Option A)
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },

    # default media (public) - optional: make this public by default
    "default": {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": CLOUD_PUBLIC_BUCKET_NAME,
            "location": "media",
            "file_overwrite": False,
            "custom_domain": PUBLIC_DOMAIN,  # ok if None
            "querystring_auth": False,  # public URLs
        },
    },

    # private media storage
    "private": {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": CLOUD_PRIVATE_BUCKET_NAME,
            "location": "private",
            "file_overwrite": False,
            "custom_domain": CLOUD_PRIVATE_CUSTOM_DOMAIN,  # often None
            "querystring_auth": True,  # SIGNED URLs
        },
    },
}

MEDIA_URL = f"https://{PUBLIC_DOMAIN}/media/"

IMAGE_MAX_SIZE_BYTES = env.int("IMAGE_MAX_SIZE_BYTES", default=5 * 1024 * 1024)
IMAGE_ORPHAN_RETENTION_HOURS = env.int("IMAGE_ORPHAN_RETENTION_HOURS", default=24)
IMAGE_ENFORCE_DOMAIN_WHITELIST = env.bool("IMAGE_ENFORCE_DOMAIN_WHITELIST", default=not DEBUG)
SUPPORT_ATTACHMENT_RETENTION_DAYS = env.int("SUPPORT_ATTACHMENT_RETENTION_DAYS", default=180)


# Database
# https://docs.djangoproject.com/en/5.1/ref/settings/#databases
# Parse the DATABASE_URL first
db_config = env.db()  # returns a dict with ENGINE, NAME, USER, PASSWORD, HOST, PORT

# Override ENGINE for PostGIS
db_config["ENGINE"] = "django.contrib.gis.db.backends.postgis"

# Add additional settings
db_config.update({
    "CONN_MAX_AGE": 60,
    "CONN_HEALTH_CHECKS": True,
    "OPTIONS": {
        "connect_timeout": 30,#3,
        "client_encoding": "UTF8",
    },
    "POOL": {
        "POOL_SIZE": 20,
        "MAX_OVERFLOW": 10,
        "RECYCLE": 300,
    }
})

DATABASES = {
    "default": db_config
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Ovena-food-D API",
    "DESCRIPTION": "API with JWT authentication",
    "VERSION": "1.0.0",
    "SECURITY": [{"BearerAuth": []}],
    "COMPONENTS": {
        "securitySchemes": {
            "BearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT",
            }
        }
    },
    "SWAGGER_UI_SETTINGS": {"persistAuthorization": True},
    "ENUM_NAME_OVERRIDES": {
        "SubscriptionAudienceEnum": (
            ("customer", "Customer"),
            ("business", "Business"),
            ("none", "None"),
        ),
        "NotificationAudienceEnum": (
            "all",
            "customers",
            "drivers",
            "businesses",
            "business_admins",
            "business_staff",
            "admins",
        ),
        "BranchComplaintTypeEnum": "ratings.models.base.BranchComplaintType.choices",
        "DriverComplaintTypeEnum": "ratings.models.base.DriverComplaintType.choices",
        "BranchDeliveryMethodEnum": (
            ("instant", "Instant"),
            ("scheduled", "Scheduled"),
        ),
        "PointsEventTypeEnum": "points.models.PointsLedgerEntry.EVENT_CHOICES",
        "DriverGenderEnum": (
            ("male", "Male"),
            ("female", "Female"),
            ("other", "Other"),
            ("na", "Prefer not to say"),
        ),
        "SupportTicketOwnerRoleEnum": "support_center.models.SupportTicket.OWNER_CHOICES",
        "CouponScopeEnum": "coupons_discount.models.models.Coupons.SCOPE_CHOICES",
        "OrderStatusEnum": "menu.models.enums.OrderStatus.choices",
        "SupportTicketStatusEnum": "support_center.models.SupportTicket.STATUS_CHOICES",
        "ImageAssetStatusEnum": "image.models.ImageAsset.STATUS_CHOICES",
        "ApprovalDecisionStatusEnum": ("approved", "rejected"),
        "BusinessPinResetStatusEnum": "accounts.models.security.BusinessPinResetRequest.STATUS_CHOICES",
        "WithdrawalStatusEnum": "payments.models.models.Withdrawal.STATUS_CHOICES",
        "WithdrawalStrategyEnum": "payments.models.models.Withdrawal.STRATEGY_CHOICES",
        "BusinessWithdrawalStrategyEnum": ("batch", "realtime"),
    },
}

# Password validation
# https://docs.djangoproject.com/en/5.1/ref/settings/#auth-password-validators

PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.BCryptSHA256PasswordHasher",
]

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',},
]

# email service
EMAIL_BACKEND = "anymail.backends.amazon_ses.EmailBackend"

DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL")
SERVER_EMAIL = env("SERVER_EMAIL")

ANYMAIL = {
    "RESEND_API_KEY": env("RESEND_API_KEY"),
    # "BREVO_API_KEY": env("BREVO_API_KEY"),
}

## emails
PRODUCT_NAME = env("PRODUCT_NAME", default="ovena-logistics")
WEBSITE_URL = env("WEBSITE_URL", default="https://www.ovenalogistics.com/")
EMAIL_LOGO_URL = env("EMAIL_LOGO_URL", default="https://pub-db5f714a040140489df7a6fc1372c2ab.r2.dev/ovena/images/logo%204.png") 

EMAIL_BRANDING = {
    "PRODUCT_NAME":  PRODUCT_NAME,
    "WEBSITE_URL": WEBSITE_URL,
    "LOGO_URL": EMAIL_LOGO_URL
    # "SUPPORT_EMAIL"
}

# Phone number settings
PHONENUMBER_DEFAULT_REGION = "NG"
PHONENUMBER_DB_FORMAT = "E164"

# TIMEZONE & LANGUAGE
LANGUAGE_CODE = "en-us"
TIME_ZONE = env("TIME_ZONE", default="UTC")
USE_I18N = True
USE_TZ = True

# STATIC & MEDIA
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# Default primary key field type
# https://docs.djangoproject.com/en/5.1/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
