import logging
import re
from typing import Optional
from uuid import uuid4

import httpx

from app.shared.http import client as http_client
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import PointStruct, Filter, FieldCondition, MatchValue

from app.config import get_settings
from app.rag.embedder import embed_single, embed_texts
from app.rag.chunker import Chunk

settings = get_settings()
logger = logging.getLogger("nexadesk.rag")

def _no_match() -> dict:
    # A function, not a shared dict: a shallow copy would share `chunks`.
    return {"confidence": "NO_MATCH", "chunks": [], "max_score": 0.0, "context_text": ""}

# Confidence thresholds, in two sets, because the two scoring paths are not on
# the same scale.
#
# Jina returns a calibrated 0-1 relevance score. Without a JINA_API_KEY the
# reranker is skipped and the score is raw cosine similarity from the embedding
# model, which is compressed into a much narrower band: measured against this
# corpus, clearly relevant queries land at 0.41-0.74 while irrelevant ones are
# filtered out entirely by SCORE_MIN and score 0.
#
# Applying the Jina thresholds to cosine scores marked correct retrievals
# NO_MATCH — the receptionist would retrieve the right listing and then refuse
# to quote its price, which looks identical to having no knowledge base at all.
# Reranked thresholds are low on purpose. Anything reaching the reranker has
# already cleared the SCORE_MIN cosine pre-filter, so irrelevant queries return
# no chunks at all and score 0.000 — the reranker is not being asked to separate
# relevant from irrelevant, only to order what survived. Measured here, valid
# queries span 0.26-0.82: short or vague ones ("do you have anything in
# London?") score far lower than precise ones ("Canary Wharf apartment") despite
# matching real inventory, so a high bar silently discards ordinary caller
# phrasing.
SCORE_CONFIDENT_RERANKED = 0.60
SCORE_PARTIAL_RERANKED = 0.15

SCORE_CONFIDENT_COSINE = 0.62
SCORE_PARTIAL_COSINE = 0.38

SCORE_MIN = 0.30  # below this, don't even return

# How many of a company's chunks the filtered technical search scans before
# keeping only the technical documents. The studio's whole knowledge base is
# ~45 chunks, so this reaches all of them; on a large tenant corpus it bounds
# the work, and that vertical has no technical documents anyway.
_TECHNICAL_SCAN_LIMIT = 60


async def store_chunks(
    chunks: list[Chunk],
    company_id: str,
    doc_id: str,
    metadata: dict,
    client: AsyncQdrantClient,
) -> int:
    """Embed and upsert all chunks into Qdrant. Returns count stored."""
    if not chunks:
        return 0

    texts = [c.text for c in chunks]
    vectors = await embed_texts(texts)

    points = []
    # strict=True: a length mismatch means the embedder returned fewer vectors
    # than chunks, which would otherwise silently drop the tail of a document
    # from the knowledge base with no error.
    for chunk, vector in zip(chunks, vectors, strict=True):
        payload = {
            "text": chunk.text,
            "company_id": company_id,
            "doc_id": doc_id,
            "chunk_index": chunk.chunk_index,
            "chunk_type": chunk.chunk_type,
            "section_title": chunk.section_title,
            **metadata,
        }
        points.append(PointStruct(id=str(uuid4()), vector=vector, payload=payload))

    await client.upsert(collection_name=settings.QDRANT_COLLECTION, points=points)
    return len(points)


async def _rerank_with_jina(
    query: str, chunks: list[dict], top_n: int, timeout: float = 5.0,  # noqa: ASYNC109
) -> tuple[list[dict], bool]:
    # ASYNC109 wants asyncio.timeout instead of a timeout parameter. Here the
    # value is handed straight to httpx, which is the right mechanism for an
    # HTTP call - it distinguishes connect from read and cancels the socket
    # rather than leaving a request running behind an abandoned task.
    """
    Re-rank chunks using Jina. Falls back to the original order on any error.

    Returns (chunks, reranked). The flag matters: the caller must know which
    scale the scores are on before comparing them to a threshold.

    `timeout` exists because this is a third sequential network call on a path
    that has already paid for an embedding and a search, and the caller on a
    phone line hears every second of it as silence. Measured against
    production it usually answers in 0.62-0.94s but has been seen to take
    5s - the old fixed timeout - which is a dead call, not a slow one. Voice
    passes a short budget and accepts the cosine-ordered fallback on the rare
    timeout; chat keeps the long one, where a slow rerank is invisible.
    """
    if not settings.JINA_API_KEY or not chunks:
        return chunks[:top_n], False
    try:
        res = await http_client().post(
            "https://api.jina.ai/v1/rerank",
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {settings.JINA_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": settings.JINA_RERANKER_MODEL,
                "query": query,
                "documents": [c["text"] for c in chunks],
                "top_n": min(top_n, len(chunks)),
            },
        )
        if res.status_code != 200:
            return chunks[:top_n], False
        reranked = []
        for r in res.json().get("results", []):
            c = dict(chunks[r["index"]])
            c["score"] = round(r["relevance_score"], 3)
            reranked.append(c)
        return reranked, True
    except Exception:
        return chunks[:top_n], False


async def query_with_confidence(
    query: str,
    company_id: str,
    property_id: Optional[str] = None,
    top_k: int = 5,
    client: Optional[AsyncQdrantClient] = None,
    rerank_timeout: float = 5.0,
) -> dict:
    """
    Query Qdrant and return chunks with a confidence assessment.
    Fetches top_k * 3 candidates, Jina re-ranks to top_k, then scores confidence.

    `rerank_timeout` bounds how long the reranker may stall the caller before
    we fall back to Qdrant's own ordering. Skipping the reranker outright was
    tried and rejected: on this corpus the cosine thresholds below are tuned
    for the real-estate knowledge base, and an ai_studio query as ordinary as
    "what do you build" scored between SCORE_MIN and SCORE_PARTIAL_COSINE,
    so dropping the reranker turned a good answer into NO_MATCH. Losing the
    answer is a worse failure than half a second of latency, so the reranker
    stays and only its tail is capped.

    Returns:
      {
        "confidence": "CONFIDENT" | "PARTIAL" | "NO_MATCH",
        "chunks": [{"text": ..., "score": ..., "metadata": ...}],
        "max_score": float,
        "context_text": str,   # formatted for LLM injection
      }
    """
    if client is None:
        from app.dependencies import _qdrant_client
        client = _qdrant_client

    conditions = [FieldCondition(key="company_id", match=MatchValue(value=company_id))]
    if property_id:
        conditions.append(FieldCondition(key="property_id", match=MatchValue(value=property_id)))

    # Fetch 3× candidates so Jina has a wider pool to re-rank
    fetch_k = top_k * 3
    # An unreachable knowledge base must cost the answer, not the conversation.
    # Qdrant Cloud suspends an idle free cluster (it did, 2026-10-27), and with
    # this call unguarded every chat message became an HTTP 500 and every phone
    # turn an exception. NO_MATCH routes the reply through the weak-match path,
    # which says what it doesn't know and hands over the email address.
    try:
        query_vector = await embed_single(query)
        results = await client.search(
            collection_name=settings.QDRANT_COLLECTION,
            query_vector=query_vector,
            query_filter=Filter(must=conditions),
            limit=fetch_k,
            score_threshold=SCORE_MIN,
            with_payload=True,
        )
    except Exception:
        logger.exception("knowledge search failed; answering without the knowledge base")
        return _no_match()

    if not results:
        return _no_match()

    candidates = [
        {
            "text": r.payload.get("text", ""),
            "score": round(r.score, 3),
            "metadata": {k: v for k, v in r.payload.items() if k != "text"},
        }
        for r in results
    ]

    # Jina re-rank — narrows candidates to top_k, best match first
    chunks, reranked = await _rerank_with_jina(
        query, candidates, top_n=top_k, timeout=rerank_timeout
    )

    max_score = max(c["score"] for c in chunks) if chunks else 0.0

    confident_at = SCORE_CONFIDENT_RERANKED if reranked else SCORE_CONFIDENT_COSINE
    partial_at = SCORE_PARTIAL_RERANKED if reranked else SCORE_PARTIAL_COSINE

    if max_score >= confident_at:
        confidence = "CONFIDENT"
    elif max_score >= partial_at:
        confidence = "PARTIAL"
    else:
        confidence = "NO_MATCH"

    context_text = _format_context(chunks)

    return {
        "confidence": confidence,
        "chunks": chunks,
        "max_score": round(max_score, 3),
        "context_text": context_text,
    }


# Questions about the receptionist itself rather than about the business. The
# list is deliberately broad: a false positive costs one extra filtered search
# against five chunks, a false negative costs the answer.
_TECHNICAL_QUESTION = re.compile(
    r"\b("
    r"architect\w*|built|build|building|stack|under the hood|how (do|does|did)"
    r"|latency|fast|slow|model|llm|gpt|rag|retriev\w*|embed\w*|vector|qdrant"
    r"|rerank\w*|hallucinat\w*|prompt|inject\w*|tenant|tenancy|isolat\w*"
    r"|deploy\w*|host\w*|render|scale|scaling|concurren\w*|fail\w*|fallback"
    r"|test\w*|secur\w*|websocket|stream\w*|transcri\w*|speech|voice pipeline"
    r"|tts|stt|deepgram|twilio|limitation\w*|improve\w*|tech|technical|database"
    r")\b",
    re.IGNORECASE,
)


async def technical_context(
    query: str,
    company_id: str,
    filenames: Optional[list[str]],
    client: Optional[AsyncQdrantClient] = None,
    top_k: int = 5,
    rerank_timeout: float = 5.0,
) -> str:
    """
    A second retrieval restricted to the documents that answer "how is this
    built", returned as context to put ABOVE the ordinary results.

    An open search does find those documents, but not at the top: "how is the
    receptionist built, and what is the architecture?" ranked three chunks of
    service description above the first technical one, and the model then
    answered "I can't provide specific details about the architecture" - the
    worst possible reply on a line whose third topic is how it works. Ranking
    is the whole problem, so the fix is a filtered search rather than a wider
    one or a longer prompt.

    Returns "" when the vertical has no technical documents, when the question
    is not about the system, or when nothing matches - callers then behave
    exactly as they did before.
    """
    if not filenames or not _TECHNICAL_QUESTION.search(query):
        return ""

    if client is None:
        from app.dependencies import _qdrant_client
        client = _qdrant_client

    # Filtered in Python rather than in Qdrant: the collection has no keyword
    # index on `filename`, and a filter on an unindexed payload key is a 400,
    # not a slow query. Creating one would be a live schema change for a corpus
    # of a few dozen chunks, so instead the scan is wide enough to reach every
    # technical chunk and the unwanted documents are dropped on the way out.
    try:
        query_vector = await embed_single(query)
        results = await client.search(
            collection_name=settings.QDRANT_COLLECTION,
            query_vector=query_vector,
            query_filter=Filter(must=[
                FieldCondition(key="company_id", match=MatchValue(value=company_id))
            ]),
            limit=_TECHNICAL_SCAN_LIMIT,
            # No score_threshold, unlike the open search. SCORE_MIN exists to stop
            # an unrelated question dragging in a random listing, but here the
            # documents have already been chosen as the right ones, so a low cosine
            # score only means the question was broad. Measured: with the threshold
            # on, "how is this built, what is the architecture?" left TWO of the 22
            # technical chunks standing and the one naming the stack was not among
            # them; with it off, the stack and model chunks rank 3rd and 4th.
            with_payload=True,
        )
    except Exception:
        # Same reasoning as query_with_confidence: "" is the documented
        # "behave as before" value, and the open search reports the outage.
        logger.exception("technical search failed; continuing without it")
        return ""

    wanted = set(filenames)
    kept = [
        {
            "text": r.payload.get("text", ""),
            "score": round(r.score, 3),
            "metadata": {k: v for k, v in r.payload.items() if k != "text"},
        }
        for r in results
        if r.payload.get("filename") in wanted
    ]
    if not kept:
        return ""

    # Cosine order, not reranked. On a question this broad the reranker's
    # scores collapse to noise - 0.061 and 0.036 across the whole technical
    # corpus - and it put "if asked something not covered here" first, which is
    # the one chunk that makes the reply hedge. Cosine ordering put the model
    # and stack chunks in the top four instead. It also saves a network hop on
    # a live call, which is the budget this runs in.
    return _format_context(kept[:top_k])


async def delete_doc_chunks(doc_id: str, client: AsyncQdrantClient) -> None:
    """Remove all Qdrant points for a given doc_id."""
    await client.delete(
        collection_name=settings.QDRANT_COLLECTION,
        points_selector=Filter(
            must=[FieldCondition(key="doc_id", match=MatchValue(value=doc_id))]
        ),
    )


def _format_context(chunks: list[dict]) -> str:
    """Format retrieved chunks into a string for system prompt injection."""
    parts = []
    for i, c in enumerate(chunks, 1):
        score_pct = int(c["score"] * 100)
        title = c["metadata"].get("section_title", "")
        header = f"[Source {i} — {score_pct}% match{f' | {title}' if title else ''}]"
        parts.append(f"{header}\n{c['text']}")
    return "\n\n---\n\n".join(parts)
