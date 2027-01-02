"""RAG service for filing chunks stored in Qdrant."""

import hashlib
import json
import logging
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, FieldCondition, Filter, MatchValue, PointStruct, VectorParams

from app.core.config import settings

logger = logging.getLogger(__name__)

COLLECTION_NAME = "filing_chunks"
VECTOR_SIZE = 384
EMBEDDING_VERSION = "tfidf-v1"


class RAGService:
    def __init__(self) -> None:
        self._qdrant: Optional[QdrantClient] = None
        self._vectorizer: Any = None

    @property
    def qdrant(self) -> QdrantClient:
        if self._qdrant is None:
            if settings.QDRANT_MODE == "local":
                local_path = settings.QDRANT_LOCAL_PATH or str(settings.project_root / "qdrant_data")
                Path(local_path).mkdir(parents=True, exist_ok=True)
                self._qdrant = QdrantClient(path=local_path)
            else:
                self._qdrant = QdrantClient(
                    host=settings.QDRANT_HOST,
                    port=settings.QDRANT_PORT,
                    timeout=10.0,
                )
        return self._qdrant

    def _vectorizer_path(self) -> Path:
        base = Path(settings.QDRANT_LOCAL_PATH or settings.project_root / "qdrant_data")
        return base / "filing_tfidf_vectorizer.joblib"

    def _vectorizer_meta_path(self) -> Path:
        return self._vectorizer_path().with_suffix(".meta.json")

    @staticmethod
    def _corpus_fingerprint(corpus: List[str]) -> str:
        digest = hashlib.sha256()
        for text in corpus:
            digest.update(text.encode("utf-8", "ignore"))
            digest.update(b"\x00")
        return digest.hexdigest()[:16]

    def _write_vectorizer_meta(self, corpus: List[str]) -> None:
        self._vectorizer_meta_path().write_text(
            json.dumps({"chunks": len(corpus), "fingerprint": self._corpus_fingerprint(corpus)}),
            encoding="utf-8",
        )

    def _get_or_create_vectorizer(self, corpus: Optional[List[str]] = None):
        from sklearn.feature_extraction.text import TfidfVectorizer
        import joblib

        if self._vectorizer is not None:
            return self._vectorizer

        v_path = self._vectorizer_path()
        if v_path.exists():
            self._vectorizer = joblib.load(str(v_path))
            return self._vectorizer

        if not corpus:
            corpus = ["placeholder filing text for vectorizer initialization"]

        self._vectorizer = TfidfVectorizer(
            max_features=VECTOR_SIZE,
            ngram_range=(1, 2),
            stop_words="english",
            sublinear_tf=True,
        )
        self._vectorizer.fit(corpus)
        v_path.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(self._vectorizer, str(v_path))
        self._write_vectorizer_meta(corpus)
        return self._vectorizer

    def generate_embedding(self, text: str, corpus: Optional[List[str]] = None) -> List[float]:
        if not text.strip():
            raise ValueError("Cannot embed empty text")
        vectorizer = self._get_or_create_vectorizer(corpus)
        vec = vectorizer.transform([text]).toarray()[0]
        if len(vec) < VECTOR_SIZE:
            vec = np.pad(vec, (0, VECTOR_SIZE - len(vec)))
        else:
            vec = vec[:VECTOR_SIZE]
        norm = np.linalg.norm(vec)
        if norm > 0:
            vec = vec / norm
        return vec.tolist()

    def ensure_collection(self) -> None:
        collections = [c.name for c in self.qdrant.get_collections().collections]
        if COLLECTION_NAME not in collections:
            self.qdrant.create_collection(
                collection_name=COLLECTION_NAME,
                vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
            )

    def upsert_chunks(self, chunks: List[Dict[str, Any]], corpus: List[str]) -> int:
        self.ensure_collection()
        # Upsert in batches instead of building every PointStruct first: with
        # the full-PDF corpus (12k chunks x 384-d vectors) the all-at-once
        # list alone is >150 MB and OOMs a 512 MB instance at startup.
        batch_size = 64
        for start in range(0, len(chunks), batch_size):
            batch: List[PointStruct] = []
            for chunk in chunks[start : start + batch_size]:
                text = chunk["text"]
                embedding = self.generate_embedding(text, corpus=corpus)
                key = (
                    f"{chunk['company_id']}:{chunk.get('filing_year')}:"
                    f"{chunk.get('page')}:{chunk.get('chunk_index')}"
                )
                point_id = chunk.get("point_id") or str(uuid.uuid5(uuid.NAMESPACE_URL, key))
                payload = {
                    "company_id": chunk["company_id"],
                    "filing_year": chunk.get("filing_year", ""),
                    "doc_title": chunk.get("doc_title", ""),
                    "page": chunk.get("page", 0),
                    "chunk_index": chunk.get("chunk_index", 0),
                    "text": text[:2000],
                }
                batch.append(PointStruct(id=point_id, vector=embedding, payload=payload))
            self.qdrant.upsert(collection_name=COLLECTION_NAME, points=batch)
        return len(chunks)

    def search(self, company_id: str, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        return self.search_all(query, top_k=top_k, company_id=company_id)

    def search_all(
        self, query: str, top_k: int = 5, company_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Search across the filing corpus, optionally scoped to one company."""
        self.ensure_collection()
        embedding = self.generate_embedding(query)
        query_filter = None
        if company_id:
            query_filter = Filter(
                must=[FieldCondition(key="company_id", match=MatchValue(value=company_id))]
            )
        results = self.qdrant.search(
            collection_name=COLLECTION_NAME,
            query_vector=embedding,
            query_filter=query_filter,
            limit=top_k,
        )
        hits = []
        for hit in results:
            payload = hit.payload or {}
            hits.append(
                {
                    "score": hit.score,
                    "company_id": payload.get("company_id", ""),
                    "doc_title": payload.get("doc_title", ""),
                    "page": payload.get("page", 0),
                    "filing_year": payload.get("filing_year", ""),
                    "excerpt": payload.get("text", "")[:2000],
                }
            )
        return hits

    def count_chunks(self, company_id: Optional[str] = None) -> int:
        try:
            self.ensure_collection()
            filt = None
            if company_id:
                filt = Filter(must=[FieldCondition(key="company_id", match=MatchValue(value=company_id))])
            result = self.qdrant.count(collection_name=COLLECTION_NAME, count_filter=filt)
            return int(result.count)
        except Exception:
            return 0

    def load_chunks_from_manifest(self, manifest_path: Path) -> int:
        if not manifest_path.exists():
            return 0
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        chunks = data.get("chunks", [])
        if not chunks:
            return 0
        try:
            collections = [c.name for c in self.qdrant.get_collections().collections]
            if COLLECTION_NAME in collections:
                self.qdrant.delete_collection(COLLECTION_NAME)
        except Exception:
            logger.warning("Could not reset Qdrant collection before reseed")
        self._vectorizer = None
        corpus = [c["text"] for c in chunks]
        v_path = self._vectorizer_path()
        if v_path.exists():
            # Reuse a vectorizer that was prefit for exactly this corpus (the
            # Docker image ships one built at image-build time). Refitting
            # TF-IDF on the full corpus peaks at ~400 MB and OOMs the 512 MB
            # free instance at startup. Refit only when the fingerprint differs.
            try:
                meta = json.loads(self._vectorizer_meta_path().read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
            if meta.get("fingerprint") != self._corpus_fingerprint(corpus):
                v_path.unlink()
                try:
                    self._vectorizer_meta_path().unlink()
                except OSError:
                    pass
        return self.upsert_chunks(chunks, corpus=corpus)


rag_service = RAGService()
