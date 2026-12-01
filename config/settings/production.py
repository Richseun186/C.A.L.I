from django.core.exceptions import ImproperlyConfigured

from .base import *

DEBUG = False

# Production must supply its own SECRET_KEY; the shared base default is a
# hardcoded, publicly known value intended for local development only.
if SECRET_KEY == INSECURE_SECRET_KEY:
    raise ImproperlyConfigured(
        "SECRET_KEY is unset. Set the SECRET_KEY environment variable to a "
        "long random value before running in production."
    )

ALLOWED_HOSTS = env.list('ALLOWED_HOSTS', default=['.onrender.com', 'localhost', '127.0.0.1', 'portal.calischools.ng'])

RENDER_EXTERNAL_HOSTNAME = os.environ.get('RENDER_EXTERNAL_HOSTNAME')
if RENDER_EXTERNAL_HOSTNAME:
    ALLOWED_HOSTS.append(RENDER_EXTERNAL_HOSTNAME)

# Origins allowed to POST (forms, HTMX, admin). Must include every host the
# portal is served from, otherwise Django rejects the request with a CSRF 403.
CSRF_TRUSTED_ORIGINS = env.list('CSRF_TRUSTED_ORIGINS', default=[
    'https://*.onrender.com',
    'https://portal.calischools.ng',
    'https://calischools.ng',
])
if RENDER_EXTERNAL_HOSTNAME:
    CSRF_TRUSTED_ORIGINS.append(f'https://{RENDER_EXTERNAL_HOSTNAME}')

SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

DATABASES = {
    'default': env.db('DATABASE_URL')
}

# Transactional email: default to SMTP in production. Provide EMAIL_HOST,
# EMAIL_PORT, EMAIL_HOST_USER, EMAIL_HOST_PASSWORD and DEFAULT_FROM_EMAIL.
EMAIL_BACKEND = env('EMAIL_BACKEND', default='django.core.mail.backends.smtp.EmailBackend')

# Strict production security
SECURE_SSL_REDIRECT = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_HSTS_SECONDS = 31536000
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'

# WhiteNoise for static asset serving in production
MIDDLEWARE.insert(1, 'whitenoise.middleware.WhiteNoiseMiddleware')

# Use compressed storage WITHOUT a manifest. The manifest version raises
# ValueError (500) on admin/login pages when the manifest entry is missing.
# CompressedStaticFilesStorage serves gzip/brotli-compressed assets while
# keeping {% static %} paths stable, so pages never crash on static lookup.
# On Django 5, STORAGES is the supported setting (STATICFILES_STORAGE was
# removed). Preserve any 'default' media storage defined in base.
STORAGES = {
    **globals().get('STORAGES', {}),
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage',
    },
}
