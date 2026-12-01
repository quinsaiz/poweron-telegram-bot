import os

# Production modules create settings and the Telegram bot at import time. Keep the
# environment valid for every test module before collection imports them. Individual
# test modules may still patch these values for their own imports.
os.environ.setdefault("BOT_TOKEN", "123:test-only-token")
os.environ.setdefault("POWERON_CITY_ID", "21005")
os.environ.setdefault("POWERON_API_URL", "https://api-poweron.toe.com.ua/api")
