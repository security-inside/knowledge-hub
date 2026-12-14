"""simple link index: drop chunks and embeddings, search documents by title/summary/keywords

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-14

Each saved link is now one row with a short AI summary and search keywords; full-text search runs
on the document itself (see docs/DECISIONS.md, ADR-019). Chunks, vectors and embedding models
are dropped. The pgvector extension is left installed (harmless, and the image still ships it).
"""
from typing import Sequence, Union

import pgvector.sqlalchemy  # noqa: F401  (used by the downgrade)
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: Union[str, Sequence[str], None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SEARCH_TEXT = (
    "coalesce(title, '') || ' ' || coalesce(summary, '') || ' ' || coalesce(keywords, '') || ' ' || "
    "coalesce(user_note, '')"
)
SEARCH_TSV = (
    f"to_tsvector('simple'::regconfig, {SEARCH_TEXT}) || to_tsvector('english'::regconfig, {SEARCH_TEXT}) || "
    f"to_tsvector('spanish'::regconfig, {SEARCH_TEXT})"
)


def upgrade() -> None:
    op.drop_index("ix_document_chunks_search_tsv", table_name="document_chunks", postgresql_using="gin")
    op.drop_index("ix_document_chunks_embedding_model_id", table_name="document_chunks")
    op.drop_index(
        "ix_document_chunks_embedding_hnsw",
        table_name="document_chunks",
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    op.drop_index("ix_document_chunks_document_id", table_name="document_chunks")
    op.drop_table("document_chunks")
    op.drop_index("uq_embedding_models_single_active", table_name="embedding_models", postgresql_where=sa.text("active"))
    op.drop_table("embedding_models")

    # The destination a saved post points to (second level), when that is what was summarised.
    op.add_column("documents", sa.Column("link_url", sa.Text(), nullable=True))
    # Search terms chosen by the AI (synonyms, both languages), plus the tags.
    op.add_column("documents", sa.Column("keywords", sa.Text(), nullable=True))
    op.add_column(
        "documents",
        sa.Column("search_tsv", postgresql.TSVECTOR(), sa.Computed(SEARCH_TSV, persisted=True), nullable=False),
    )
    op.create_index("ix_documents_search_tsv", "documents", ["search_tsv"], unique=False, postgresql_using="gin")


def downgrade() -> None:
    op.drop_index("ix_documents_search_tsv", table_name="documents", postgresql_using="gin")
    op.drop_column("documents", "search_tsv")
    op.drop_column("documents", "keywords")
    op.drop_column("documents", "link_url")

    op.create_table(
        "embedding_models",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("model_name", sa.String(length=255), nullable=False),
        sa.Column("version", sa.String(length=128), server_default="", nullable=False),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("dimensions > 0", name=op.f("ck_embedding_models_positive_dimensions")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_embedding_models")),
        sa.UniqueConstraint("provider", "model_name", "version", "dimensions", name="uq_embedding_models_identity"),
    )
    op.create_index(
        "uq_embedding_models_single_active", "embedding_models", ["active"], unique=True, postgresql_where=sa.text("active")
    )
    op.create_table(
        "document_chunks",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("document_id", sa.BigInteger(), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), server_default="content", nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=False),
        sa.Column("embedding", pgvector.sqlalchemy.vector.VECTOR(dim=1024), nullable=True),
        sa.Column("embedding_model_id", sa.Integer(), nullable=True),
        sa.Column(
            "search_tsv",
            postgresql.TSVECTOR(),
            sa.Computed(
                "to_tsvector('english'::regconfig, content) || to_tsvector('spanish'::regconfig, content)",
                persisted=True,
            ),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("kind IN ('content', 'overview')", name=op.f("ck_document_chunks_valid_kind")),
        sa.CheckConstraint(
            "(embedding IS NULL) = (embedding_model_id IS NULL)", name=op.f("ck_document_chunks_embedding_has_model")
        ),
        sa.CheckConstraint("chunk_index >= 0", name=op.f("ck_document_chunks_non_negative_index")),
        sa.ForeignKeyConstraint(
            ["document_id"], ["documents.id"], name=op.f("fk_document_chunks_document_id_documents"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["embedding_model_id"],
            ["embedding_models.id"],
            name=op.f("fk_document_chunks_embedding_model_id_embedding_models"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_document_chunks")),
        sa.UniqueConstraint("document_id", "chunk_index", name="uq_document_chunks_position"),
    )
    op.create_index("ix_document_chunks_document_id", "document_chunks", ["document_id"], unique=False)
    op.create_index(
        "ix_document_chunks_embedding_hnsw",
        "document_chunks",
        ["embedding"],
        unique=False,
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    op.create_index("ix_document_chunks_embedding_model_id", "document_chunks", ["embedding_model_id"], unique=False)
    op.create_index(
        "ix_document_chunks_search_tsv", "document_chunks", ["search_tsv"], unique=False, postgresql_using="gin"
    )
