from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.secrets_loader import load_secrets_into_env

# Pull server secrets from AWS Secrets Manager (only when AWS_SECRET_NAME is set)
# BEFORE Settings() reads the environment. Local dev keeps using .env.
load_secrets_into_env()


def _default_data_dir() -> Path:
    return Path(__file__).resolve().parent.parent.parent / "data"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8-sig",
        extra="ignore",
    )

    openai_api_key: str = ""
    ingest_token: str = ""
    # Comma-separated allowed browser origins, e.g. https://app.example.com
    cors_origins: str = "http://localhost:3000"

    chroma_path: Path = Path("../vector_store")
    # OpenAI embeddings. Changing the model requires a re-ingest (new vector size).
    embedding_model: str = "text-embedding-3-small"
    data_dir: Path = _default_data_dir()

    redis_url: str = ""
    embedding_cache_ttl_seconds: int = 86_400

    # GraphRAG: sentence-aligned text units (no overlap) + persisted knowledge graph.
    unit_max_chars: int = 2400
    graph_path: Path = Path("../vector_store/graph.json")
    extract_cache_path: Path = Path("../vector_store/extract_cache.jsonl")
    extract_model: str = "gpt-4o-mini"  # bulk graph extraction/reports: cheap model; empty = use chat model
    extract_workers: int = 8
    community_max_summaries: int = 120
    graph_expand_candidates: int = 12
    graph_herb_blocks: int = 10  # per-herb fact blocks for constraint queries (vata+kapha, not pitta)
    # GraphRAG query modes: 'auto' routes local vs global; local is the fast default.
    search_mode: str = "auto"  # auto | local | global
    search_router_llm: bool = False  # one extra gpt-4o-mini call only for ambiguous questions
    global_search_level: int = 1  # community hierarchy level used for map-reduce
    global_map_workers: int = 4
    global_map_batch_chars: int = 12000  # ~3k tokens of reports per map call
    global_max_reports: int = 60
    global_max_points: int = 12
    global_reduce_chars: int = 6000
    retrieval_top_k: int = 8

    openai_chat_model: str = "gpt-5.6-luna"
    # Only sent to reasoning models (gpt-5*, o-series). "low" keeps latency/cost down.
    openai_reasoning_effort: str = "low"
    openai_vision_model: str = "gpt-4o-mini"
    openai_plant_vision_model: str = "gpt-4.1"
    # Voice: speech-to-text and streamed text-to-speech.
    openai_stt_model: str = "gpt-4o-mini-transcribe"
    openai_tts_model: str = "gpt-4o-mini-tts"
    openai_tts_voice: str = "coral"

    database_url: str = (
        "postgresql+psycopg://rag:rag@localhost:5432/ragchat"
    )
    chat_history_limit: int = 20
    session_summary_max_chars: int = 2000
    chat_history_max_chars: int = 12000

    upload_dir: Path = Path("./uploads")
    max_upload_mb: int = 20
    prescription_extraction_min_chars: int = 80
    vision_pdf_max_pages: int = 3

    tavily_api_key: str = ""
    tavily_trusted_domains: str = (
        "fda.gov,nih.gov,who.int,nlm.nih.gov,ncbi.nlm.nih.gov,medlineplus.gov"
    )
    unsplash_access_key: str = ""

    # Amazon Cognito (user authentication). Region falls back to AWS_REGION, then ap-southeast-2.
    cognito_region: str = ""
    cognito_user_pool_id: str = ""
    cognito_app_client_id: str = ""
    cognito_jwks_url: str = ""  # optional override of the pool's JWKS URL
    cognito_jwt_leeway_seconds: int = 60
    cognito_allowed_token_use: str = "id,access"

    chromadb_upsert_batch_size: int = 4500

    # Chat caches (Redis; fail-open). See app/cache/response_cache.py.
    response_cache_enabled: bool = True
    response_cache_ttl_seconds: int = 86_400
    retrieval_cache_ttl_seconds: int = 3_600
    cache_max_value_bytes: int = 65_536
    cache_stream_chunk_chars: int = 24
    cache_stream_delay_ms: int = 12  # pacing when replaying a cached answer


settings = Settings()
