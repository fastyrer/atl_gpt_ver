import logging
from fastapi import FastAPI
from .logging import setup_json_logging
from .settings import settings

setup_json_logging()
logger = logging.getLogger("api")

# Sentry (опционально)
if settings.SENTRY_DSN:
    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration

    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        integrations=[FastApiIntegration(), LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)],
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
        environment=settings.APP_ENV,
    )

app = FastAPI(title="Project API")

@app.get("/health")
async def health():
    return {"status": "ok"}