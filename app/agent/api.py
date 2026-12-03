from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.agent.agent import answer
from app.agent.tools import TOOL_SCHEMAS
from app.config import settings

router = APIRouter(prefix="/assistant", tags=["local assistant"])


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=6000)
    history: list[dict[str, str]] = Field(default_factory=list, max_length=8)


@router.get("/status")
def assistant_status():
    return {
        "runtime": "ollama",
        "model": settings.ollama_model,
        "embed_model": settings.ollama_embed_model,
        "ollama_url": settings.ollama_url,
        "cloud_fallback": False,
        "tools": [t["function"]["name"] for t in TOOL_SCHEMAS],
    }


@router.post("/chat")
def assistant_chat(req: ChatRequest):
    return answer(req.question, req.history)
