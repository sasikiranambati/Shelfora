from sqlalchemy import Column, Float, ForeignKey, Index, LargeBinary, String, Text
from sqlalchemy.orm import relationship

from db.session import Base


class DocumentPrepSession(Base):
    """Persistent capture-session manifest so scanning survives restarts and multi-instance routing."""

    __tablename__ = "document_prep_sessions"
    __table_args__ = (
        Index("ix_doc_prep_sessions_owner_updated", "owner_key", "updated_at"),
    )

    id = Column(String(32), primary_key=True, index=True)
    owner_key = Column(String(32), nullable=False, index=True)
    manifest_json = Column(Text, nullable=False)
    created_at = Column(Float, nullable=False)
    updated_at = Column(Float, nullable=False, index=True)

    pages = relationship("DocumentPrepPage", cascade="all, delete-orphan", back_populates="session")


class DocumentPrepPage(Base):
    """Persistent original photo bytes for a capture session page."""

    __tablename__ = "document_prep_pages"
    __table_args__ = (
        Index("ix_doc_prep_pages_session_owner", "session_id", "owner_key"),
    )

    id = Column(String(32), primary_key=True, index=True)
    session_id = Column(
        String(32),
        ForeignKey("document_prep_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    owner_key = Column(String(32), nullable=False, index=True)
    original_bytes = Column(LargeBinary, nullable=False)
    created_at = Column(Float, nullable=False)

    session = relationship("DocumentPrepSession", back_populates="pages")
