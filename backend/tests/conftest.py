import os

# Settings default to production; tests run the dev profile.
os.environ.setdefault("APP_ENV", "dev")
