from datetime import datetime, timezone
import uuid

try:
    from sqlalchemy import Column, DateTime, ForeignKey, String, Text
    from sqlalchemy.orm import relationship
    from pilot.app.backend.models import Base
    HAVE_SQLALCHEMY = True
except ImportError:
    HAVE_SQLALCHEMY = False
    Base = object


def generate_uuid() -> str:
    return str(uuid.uuid4())


if HAVE_SQLALCHEMY and Base is not None:
    class ExamBlueprint(Base):
        __tablename__ = "exam_blueprints"

        id = Column(String(36), primary_key=True, default=generate_uuid)
        document_id = Column(String(36), ForeignKey("documents.id"), nullable=False, index=True)
        user_id = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
        blueprint_json = Column(Text, nullable=False)
        created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

        document = relationship("Document", foreign_keys=[document_id])
        user = relationship("User", foreign_keys=[user_id])
else:
    class ExamBlueprint:
        def __init__(self, document_id: str, user_id: str, blueprint_json: str, id: str = None, created_at: datetime = None):
            self.id = id or generate_uuid()
            self.document_id = document_id
            self.user_id = user_id
            self.blueprint_json = blueprint_json
            self.created_at = created_at or datetime.now(timezone.utc)
