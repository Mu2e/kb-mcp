"""Base embedder class for embedding generation."""

import logging
import uuid
from abc import ABC, abstractmethod
from typing import List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from .db_models import Chunk

logger = logging.getLogger(__name__)


class BaseEmbedder(ABC):
    """
    Base class for embedding generators.
    
    Subclasses must:
    - Set self.provider (str) - e.g., "openai", "sentence-transformers"
    - Set self.model (str) - e.g., "text-embedding-3-small"
    - Implement embedding_dimension property
    - Implement generate_embeddings() method
    """

    # Subclasses should set these attributes
    provider: str
    model: str

    @property
    @abstractmethod
    def embedding_dimension(self) -> int:
        """Get embedding dimension."""
        pass

    @property
    @abstractmethod
    def max_tokens(self) -> int:
        """Get maximum input tokens for the model."""
        pass

    @property
    def query_prefix(self) -> str:
        """Instruction to prepend to *queries* only, or "" for none.

        Some retrieval models are trained asymmetrically: the query is
        expected to carry a short instruction while the passage is
        embedded bare. Prefixing both sides would cancel the benefit — a
        constant prepended to every stored chunk carries no signal — so
        this is applied at query time and never at indexing time.

        Symmetric models (MiniLM, mpnet, the OpenAI embeddings) return ""
        and are embedded identically on both sides, which is why this
        lives on the embedder rather than at the search call site: the
        right answer depends on which model is loaded, and both may be
        in play at once while comparing embedding tables.
        """
        return ""

    def embed_query(self, query: str, **kwargs) -> List[float]:
        """Embed a search query, applying `query_prefix` if the model wants one.

        Use this for anything being matched *against* the index; use the
        embedder itself (`__call__` / `embed_chunks`) for the content
        going *into* it.
        """
        return self.generate_embeddings([self.query_prefix + query], **kwargs)[0]

    @abstractmethod
    def generate_embeddings(
        self,
        texts: List[str],
        batch_size: Optional[int] = None,
        **kwargs,
    ) -> List[List[float]]:
        """
        Generate embeddings for text chunks.

        Args:
            texts: List of text chunks to embed
            batch_size: Optional batch size
            **kwargs: Additional parameters

        Returns:
            List of embedding vectors (each is a list of floats)
        """
        pass

    def embed_chunks(
        self,
        chunks: List["Chunk"],
        short_name: Optional[str] = None,
        batch_size: Optional[int] = None,
        session=None,
        **kwargs,
    ) -> List[List[float]]:
        """
        Generate embeddings for chunks and store them in the database.
        
        Args:
            chunks: List of Chunk objects to embed
            short_name: Optional short name for EmbeddingConfig (if None, generates from provider-model)
            batch_size: Optional batch size for embedding generation
            session: Optional database session. If None, creates a new session.
            **kwargs: Additional parameters passed to generate_embeddings
            
        Returns:
            List of embedding vectors (each is a list of floats)
            
        Raises:
            ValueError: If number of embeddings doesn't match number of chunks
        """
        from ..database import get_db_session
        from ..database import get_db_session
        from .db_models import EmbeddingConfig, create_embedding_table, get_embedding_table_name
        
        if not chunks:
            return []
        
        # Validate chunks have IDs (must be saved to DB first)
        chunks_without_id = [c for c in chunks if not c.id]
        if chunks_without_id:
            raise ValueError(
                f"{len(chunks_without_id)} chunk(s) do not have an ID. "
                "Chunks must be saved to the database before embedding. "
                "Use session.add(chunk) and session.commit() first."
            )
        
        # Extract texts from chunks. embed_text() returns the contextual
        # prefix + clean chunk text for the embedding model, while chunk.text
        # itself stays clean for display/citation. Legacy chunks with the
        # prefix already baked into chunk.text are detected inside
        # embed_text() to avoid double-prefixing.
        texts = [chunk.embed_text() for chunk in chunks]
        
        # Generate embeddings using the abstract method
        try:
            logger.info(f"Generating embeddings for {len(texts)} text(s) using {self.provider}/{self.model}")
            embeddings = self.generate_embeddings(texts, batch_size=batch_size, **kwargs)
            logger.info(f"Successfully generated {len(embeddings)} embedding(s)")
        except Exception as e:
            logger.error(f"Error generating embeddings: {e}")
            raise
        
        # Validate that we got the right number of embeddings
        if len(embeddings) != len(chunks):
            raise ValueError(
                f"Number of embeddings ({len(embeddings)}) doesn't match "
                f"number of chunks ({len(chunks)})"
            )
        
        # Get or create EmbeddingConfig
        if short_name is None:
            # Generate default short name from provider-model
            short_name = self._generate_short_name()
        
        # Use provided session or create a new one
        should_close = session is None

        with get_db_session(session) as session:
            # Ensure database is initialized (creates base tables and enables pgvector extension)
            from ..database import init_db
            init_db()
            
            # Get or create EmbeddingConfig (each config corresponds to a table)
            config = session.query(EmbeddingConfig).filter(
                EmbeddingConfig.short_name == short_name
            ).first()
            
            if not config:
                # Create new EmbeddingConfig
                config = EmbeddingConfig(
                    short_name=short_name,
                    provider=self.provider,
                    model=self.model,
                    dimension=self.embedding_dimension,
                )
                session.add(config)
                session.flush()
                # Commit the config before creating the table to avoid transaction locks
                if should_close:
                    session.commit()
                logger.info(f"Created embedding config: {short_name} ({self.provider}/{self.model}, dim={self.embedding_dimension})")
            # If config exists, use it as-is (don't update)
            
            # Get or create embedding table (each EmbeddingConfig corresponds to a table)
            embedding_table = create_embedding_table(config.short_name, config.dimension)
            
            # Ensure pgvector extension is enabled (for PostgreSQL)
            dialect_name = session.bind.dialect.name
            if dialect_name == 'postgresql':
                from sqlalchemy import text
                try:
                    # CREATE EXTENSION IF NOT EXISTS already checks if extension exists
                    session.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                    # Only commit if we own this session — see the should_close
                    # guard just above and at line ~296; a full commit on a
                    # caller-provided session (e.g. parse_all()'s locked batch)
                    # would release that caller's row locks early.
                    if should_close:
                        session.commit()
                    else:
                        session.flush()
                except Exception as e:
                    logger.warning(f"Could not enable pgvector extension: {e}")
            
            # Create table if it doesn't exist (checkfirst=True handles existence check)
            try:
                embedding_table.create(bind=session.bind, checkfirst=True)
            except Exception as e:
                logger.error(f"Error creating embedding table: {e}", exc_info=True)
                raise
            
            # Give a new PostgreSQL embedding table its vector index: the kind
            # SEARCH_VECTOR_INDEX names (default HNSW). Only a table with no
            # vector index at all gets one here, which in practice is a table
            # just created and still empty, so the build is instant. An existing
            # table is never indexed here: on a large table that would block
            # embedding writes for minutes; `kb tools db-maintain` builds the
            # configured index there, CONCURRENTLY.
            if dialect_name == 'postgresql':
                from sqlalchemy import text, inspect as sqlalchemy_inspect
                from ...config import get_search_config
                from .embedding import hnsw_index_column, hnsw_index_name
                ivfflat_name = f"{embedding_table.name}_vector_idx"
                hnsw_names = (hnsw_index_name(embedding_table.name),
                              hnsw_index_name(embedding_table.name, half=True))
                inspector = sqlalchemy_inspect(session.bind)

                # An expression index (the half-precision one) is listed too.
                indexes = inspector.get_indexes(embedding_table.name)
                has_vector_index = any(idx['name'] in (ivfflat_name, *hnsw_names) for idx in indexes)

                if not has_vector_index:
                    kind = get_search_config()['vector_index']
                    # Quote identifiers to handle special characters like hyphens.
                    if kind in ('hnsw', 'hnsw-half'):
                        half = kind == 'hnsw-half'
                        hnsw_name = hnsw_index_name(embedding_table.name, half=half)
                        index_name, ddl = hnsw_name, f"""
                            CREATE INDEX IF NOT EXISTS "{hnsw_name}"
                            ON "{embedding_table.name}"
                            USING hnsw ({hnsw_index_column(config.dimension if half else None)})
                            WITH (m = 16, ef_construction = 64)
                        """
                    else:
                        # lists = 250 is a starting point; kb embedding
                        # optimize-index resizes it once the table has data.
                        index_name, ddl = ivfflat_name, f"""
                            CREATE INDEX IF NOT EXISTS "{ivfflat_name}"
                            ON "{embedding_table.name}"
                            USING ivfflat (embedding vector_cosine_ops)
                            WITH (lists = 250)
                        """
                    try:
                        session.execute(text(ddl))
                        session.flush()
                        logger.info(f"Created {kind} index {index_name} for {embedding_table.name}")
                    except Exception as e:
                        # If pgvector extension isn't available or index creation fails, log and continue
                        logger.warning(f"Could not create {kind} index for {embedding_table.name}: {e}")
                        logger.debug("This is OK if pgvector extension is not installed or if index already exists")

            # For existing SQLite tables, ensure the unique index exists
            # SQLite requires a unique index (not just constraint) for ON CONFLICT to work
            if dialect_name == 'sqlite':
                from sqlalchemy import inspect, text
                inspector = inspect(session.bind)
                indexes = inspector.get_indexes(embedding_table.name)
                index_names = [idx['name'] for idx in indexes if idx.get('unique') and 'chunk_id' in idx.get('column_names', [])]
                if not index_names:
                    # Unique index doesn't exist, add it
                    constraint_name = f"uq_{embedding_table.name}_chunk_id"
                    try:
                        session.execute(text(f'CREATE UNIQUE INDEX IF NOT EXISTS {constraint_name} ON "{embedding_table.name}" (chunk_id)'))
                        session.flush()
                    except Exception as e:
                        logger.warning(f"Could not create unique index on {embedding_table.name}: {e}")
            
            # Insert or update embeddings (upsert)
            from sqlalchemy import insert, func
            from sqlalchemy.dialects.postgresql import insert as pg_insert
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert
            
            embedding_rows = []
            for chunk, embedding in zip(chunks, embeddings):
                embedding_rows.append({
                    "id": str(uuid.uuid4()),
                    "chunk_id": chunk.id,
                    "embedding": embedding,
                    # created_time has a default, so we don't need to set it
                })
            
            if embedding_rows:
                # Use upsert: insert or update on conflict with chunk_id
                # Create base insert statement based on dialect
                if dialect_name == 'postgresql':
                    stmt = pg_insert(embedding_table).values(embedding_rows)
                elif dialect_name == 'sqlite':
                    stmt = sqlite_insert(embedding_table).values(embedding_rows)
                else:
                    # Fall back to regular insert (will fail on duplicate due to unique constraint)
                    stmt = insert(embedding_table).values(embedding_rows)
                
                # Apply upsert logic for dialects that support it
                if dialect_name == 'postgresql':
                    stmt = stmt.on_conflict_do_update(
                        index_elements=['chunk_id'],
                        set_={
                            'embedding': stmt.excluded.embedding,
                            'created_time': func.now(),
                        }
                    )
                elif dialect_name == 'sqlite':
                    # For SQLite, use index_elements (works with unique index)
                    stmt = stmt.on_conflict_do_update(
                        index_elements=['chunk_id'],
                        set_={
                            'embedding': stmt.excluded.embedding,
                            'created_time': func.now(),
                        }
                    )
                
                session.execute(stmt)
                if should_close:
                    session.commit()
                else:
                    session.flush()
            
            logger.info(f"Stored {len(embedding_rows)} embeddings in {config.get_table_name()}")

            return embeddings

    def _generate_short_name(self) -> str:
        """Generate default short name from provider and model."""
        # Default implementation - subclasses can override
        return f"{self.provider}-{self.model.split('-')[-1]}"

    def get_table_name(self, short_name: Optional[str] = None) -> str:
        """
        Get table name for embeddings.
        
        Args:
            short_name: Optional short name (if None, generates from provider-model)
        
        Returns:
            Table name (e.g., "embeddings_openai-small")
        """
        from .db_models import sanitize_table_name
        
        if short_name is None:
            short_name = self._generate_short_name()
        
        sanitized = sanitize_table_name(short_name)
        return f"embeddings_{sanitized}"

    def __call__(self, texts: List[str], batch_size: Optional[int] = None, **kwargs) -> List[List[float]]:
        """Make embedder callable: embedder(texts)."""
        return self.generate_embeddings(texts, batch_size=batch_size, **kwargs)

