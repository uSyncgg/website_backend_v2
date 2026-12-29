import os

from tests.support.local_database import APP_URL, MIGRATIONS_URL

# The app reads its settings when it's imported, and Python runs this file before any test module
# or conftest.py. Every value is set, so neither .env nor the shell can point tests at prod.
os.environ.update(
    {
        "PYTHON_DOTENV_DISABLED": "1",
        "ASYNC_SUPABASE_CONNECTION_URL": APP_URL,
        "SUPABASE_CONNECTION_URL": MIGRATIONS_URL,
        "SUPABASE_URL": "https://supabase.invalid",
        "SUPABASE_SECRET_KEY": "sb_secret_test",
        "SUPABASE_JWTK_URL": "https://supabase.invalid/jwks.json",
        "STRIPE_LIVE_MODE": "false",
        "STRIPE_TEST_KEY": "sk_test_fake",
        "STRIPE_TEST_WEBHOOK_KEY": "whsec_test",
        "SITEMAP_INVALIDATION_TOKEN": "test-sitemap-token",
        "RESEND_API_KEY": "re_test",
        "OPENAI_SECRET_KEY": "sk-test",
        "NOMINATIM_CONTACT": "contact@example.com",
        "MONEY_ALERT_EMAIL": "money-alerts@example.com",
    }
)
# A live key, or an address that would send a library past its fake.
for name in (
    "STRIPE_KEY",
    "STRIPE_LIVE_WEBHOOK_KEY",
    "OPENAI_BASE_URL",
    "RESEND_API_URL",
    "NOMINATIM_URL",
):
    os.environ.pop(name, None)
