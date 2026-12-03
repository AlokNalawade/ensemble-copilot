from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.agent.api import router as assistant_router
from app.agent.ollama_client import OllamaError
from app.analysis.compile_db import query_compile_units
from app.analysis.resolver import get_call_graph
from app.analysis.static_analysis import run_clang_tidy
from app.analysis.tracer import build_process_map, trace_transaction
from app.db import connect, init_db, query_inventory, read_indexed_lines, search_documents
from app.indexer import index_all_roots, index_compile_db, index_path
from app.rag import build_embeddings, hybrid_search
from app.security import ensure_loopback

_UI_INDEX = Path(__file__).resolve().parent / "ui" / "index.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_loopback()
    init_db()
    yield


app = FastAPI(title="Ensemble Copilot", version="2.2.0", lifespan=lifespan)
app.include_router(assistant_router)


class IndexRequest(BaseModel):
    path: str = Field(min_length=1, max_length=500)


class StaticAnalysisRequest(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    checks: str = Field(default="bugprone-*,clang-analyzer-*,cert-*,misc-*", max_length=300)


class EmbedRequest(BaseModel):
    batch_size: int = Field(default=16, ge=1, le=64)
    force: bool = False


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def ui_home():
    return HTMLResponse(_UI_INDEX.read_text(encoding="utf-8"))


@app.get("/health")
def health():
    return {
        "status": "ok",
        "mode": "local-only",
        "cloud_connections": False,
        "c_parser": "tree-sitter-c",
    }


@app.post("/index")
def index(req: IndexRequest):
    try:
        return index_path(req.path)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/index/all")
def index_all():
    return index_all_roots()


@app.get("/document/lines")
def document_lines(
    path: str = Query(min_length=1, max_length=500),
    start_line: int = Query(default=1, ge=1),
    end_line: int = Query(default=80, ge=1),
):
    return read_indexed_lines(path=path, start_line=start_line, end_line=end_line)


@app.post("/compile-db")
def compile_db(req: IndexRequest):
    try:
        return index_compile_db(req.path)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/compile-units")
def compile_units(
    q: str = Query(default="", max_length=200),
    limit: int = Query(20, ge=1, le=100),
):
    return {"compile_units": query_compile_units(file_query=q, limit=limit)}


@app.get("/search")
def search(
    q: str = Query(min_length=1, max_length=200),
    kind: str | None = Query(default=None, max_length=40),
    limit: int = Query(10, ge=1, le=50),
):
    return {"results": search_documents(query=q, limit=limit, kind=kind)}


@app.get("/search/hybrid")
def search_hybrid(
    q: str = Query(min_length=1, max_length=200),
    kind: str | None = Query(default=None, max_length=40),
    limit: int = Query(8, ge=1, le=30),
    use_embeddings: bool = Query(default=True),
):
    return hybrid_search(query=q, limit=limit, kind=kind, use_embeddings=use_embeddings)


@app.post("/embeddings/build")
def embeddings_build(req: EmbedRequest):
    try:
        return build_embeddings(batch_size=req.batch_size, force=req.force)
    except OllamaError as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.get("/graph")
def graph(
    limit: int = Query(250, ge=1, le=2000),
    confidence: str | None = Query(default=None, max_length=30),
    relation: str | None = Query(default=None, max_length=40),
):
    with connect() as c:
        entities = c.execute(
            "SELECT name, kind, source_path, start_line, end_line, signature "
            "FROM entities LIMIT ?",
            (limit,),
        ).fetchall()

        edge_sql = (
            "SELECT source, relation, target, source_path, line, confidence, target_path, detail "
            "FROM edges WHERE 1=1"
        )
        edge_params: list = []
        if confidence:
            edge_sql += " AND confidence = ?"
            edge_params.append(confidence)
        if relation:
            edge_sql += " AND relation = ?"
            edge_params.append(relation)
        edge_sql += " LIMIT ?"
        edge_params.append(limit)
        edges = c.execute(edge_sql, edge_params).fetchall()

    return {
        "entities": [dict(x) for x in entities],
        "edges": [dict(x) for x in edges],
        "note": "Edges carry confidence levels: 'resolved' (cross-file verified), 'ast' (AST-parsed), 'ambiguous', or 'heuristic'.",
    }


@app.get("/call-graph")
def call_graph(
    symbol: str = Query(min_length=1, max_length=200),
    direction: str = Query("both", pattern="^(callers|callees|both)$"),
    depth: int = Query(2, ge=1, le=5),
    limit: int = Query(100, ge=1, le=300),
):
    return get_call_graph(symbol=symbol, direction=direction, depth=depth, limit=limit)


@app.get("/trace")
def trace(
    start: str = Query(min_length=1, max_length=200),
    direction: str = Query("both", pattern="^(downstream|upstream|both)$"),
    max_hops: int = Query(4, ge=1, le=6),
    limit: int = Query(120, ge=1, le=300),
):
    return trace_transaction(start=start, direction=direction, max_hops=max_hops, limit=limit)


@app.get("/process-map")
def process_map(
    q: str = Query(default="", max_length=200),
    limit: int = Query(80, ge=1, le=150),
):
    return build_process_map(query=q, limit=limit)


@app.post("/analyze/static")
def analyze_static(req: StaticAnalysisRequest):
    try:
        return run_clang_tidy(req.path, checks=req.checks)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/inventory")
def inventory(
    platform: str | None = Query(default=None, pattern="^(gke|vm|pubsub|oracle|java|tuxedo|weblogic|cobol)$"),
    item_type: str | None = Query(default=None, max_length=60),
    q: str = Query(default="", max_length=200),
    limit: int = Query(50, ge=1, le=200),
):
    return {"items": query_inventory(platform=platform, item_type=item_type, query=q, limit=limit)}


@app.get("/stats")
def stats():
    with connect() as c:
        docs = c.execute("SELECT COUNT(*) n FROM documents").fetchone()["n"]
        ents = c.execute("SELECT COUNT(*) n FROM entities").fetchone()["n"]
        edges = c.execute("SELECT COUNT(*) n FROM edges").fetchone()["n"]
        units = c.execute("SELECT COUNT(*) n FROM compile_units").fetchone()["n"]
        inv_total = c.execute("SELECT COUNT(*) n FROM inventory_items").fetchone()["n"]
        chunks_total = c.execute("SELECT COUNT(*) n FROM chunks").fetchone()["n"]
        chunks_emb = c.execute("SELECT COUNT(*) n FROM chunks WHERE embedding != ''").fetchone()["n"]
        conf_rows = c.execute(
            "SELECT confidence, COUNT(*) n FROM edges GROUP BY confidence"
        ).fetchall()
        inv_rows = c.execute(
            "SELECT platform, COUNT(*) n FROM inventory_items GROUP BY platform"
        ).fetchall()
    return {
        "documents": docs,
        "entities": ents,
        "edges": edges,
        "compile_units": units,
        "chunks": chunks_total,
        "embedded_chunks": chunks_emb,
        "inventory_items": inv_total,
        "inventory_by_platform": {r["platform"]: r["n"] for r in inv_rows},
        "edge_confidence": {r["confidence"]: r["n"] for r in conf_rows},
    }
