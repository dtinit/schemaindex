from .base import *

ENABLE_ACCOUNTS = True
PERMANENT_URL_HOST = "testserver"
ALLOWED_HOSTS = [PERMANENT_URL_HOST]
SITE_URL = f"http://{PERMANENT_URL_HOST}"
TRUSTED_CONTENT_DOMAINS.append("example.com")

# The default hasher runs ~600k PBKDF2 iterations per password, which dominates
# test runtime since most factories create one or more Users. Tests never need
# real password strength, just a hasher that round-trips consistently.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

OAUTH2_PROVIDER["OIDC_ISS_ENDPOINT"] = SITE_URL
OAUTH2_PROVIDER["OAUTH2_PROTECTED_RESOURCE_IDENTIFIER"] = SITE_URL + "/mcp"
OAUTH2_PROVIDER["OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS"] = [SITE_URL]
