import os as _os

# In its default "DEV" mode LiteLLM calls load_dotenv() when imported, pulling every variable of
# a local .env (including passwords the app must not see) into the process environment. Set
# here so it applies whatever imports litellm first.
_os.environ.setdefault("LITELLM_MODE", "PRODUCTION")
