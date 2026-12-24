import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI
from starlette.middleware.cors import CORSMiddleware

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

from lib.db import client, ensure_indexes  # noqa: E402
from lib.engine import run_forever  # noqa: E402
from routers import activity, ai, ai_provider, analytics, api_keys, auth, campaigns, crm, inbox, integrations, linkedin, linkedin_oauth, notifications, placement, public_api, senders  # noqa: E402

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.index_task = asyncio.create_task(ensure_indexes())
    app.state.engine_task = asyncio.create_task(run_forever())
    yield
    app.state.engine_task.cancel()
    client.close()


app = FastAPI(lifespan=lifespan, title="Rohence Flow API", docs_url="/api/docs", openapi_url="/api/openapi.json")
api_router = APIRouter(prefix="/api")


@api_router.get("/")
async def root():
    return {"message": "OutreachForge API", "ok": True}


for r in (auth.router, api_keys.router, senders.router, campaigns.router, inbox.router, analytics.router, notifications.router, activity.router, ai.router, ai_provider.router, public_api.router, integrations.router, crm.router, linkedin.router, linkedin_oauth.router, placement.router):
    api_router.include_router(r)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include the router in the main app — keep last
app.include_router(api_router)

# Short unsubscribe links live at the origin root (/u/<token>), outside
# /api, so plain-text footers stay human-short. Same handlers as
# /api/u/<id>, which keeps working for already-sent emails.
app.add_api_route("/u/{mid}", analytics.unsubscribe_get, methods=["GET"])
app.add_api_route("/u/{mid}", analytics.unsubscribe_post, methods=["POST"])
