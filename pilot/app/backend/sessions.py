from datetime import datetime, timezone
import uuid

try:
    from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
    from sqlalchemy.orm import relationship
    from pilot.app.backend.models import Base
    HAVE_SQLALCHEMY = True
except ImportError:
    HAVE_SQLALCHEMY = False
    Base = object


def generate_uuid() -> str:
    return str(uuid.uuid4())


if HAVE_SQLALCHEMY and Base is not None:
    class ExamSession(Base):
        __tablename__ = "exam_sessions"

        id = Column(String(36), primary_key=True, default=generate_uuid)
        exam_id = Column(String(36), ForeignKey("generated_exams.id"), nullable=False, index=True)
        user_id = Column(String(36), ForeignKey("users.id"), nullable=False, index=True)
        status = Column(String(30), nullable=False, default="ACTIVE")
        started_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
        submitted_at = Column(DateTime, nullable=True)

        exam = relationship("GeneratedExam", foreign_keys=[exam_id])
        user = relationship("User", foreign_keys=[user_id])
        answers = relationship("SessionAnswer", back_populates="session", cascade="all, delete-orphan")
        evaluations = relationship("Evaluation", back_populates="session", cascade="all, delete-orphan")

    class SessionAnswer(Base):
        __tablename__ = "session_answers"

        id = Column(String(36), primary_key=True, default=generate_uuid)
        session_id = Column(String(36), ForeignKey("exam_sessions.id"), nullable=False, index=True)
        question_id = Column(String(36), ForeignKey("exam_questions.question_id"), nullable=False, index=True)
        student_answer = Column(Text, nullable=False, default="")
        updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

        __table_args__ = (
            UniqueConstraint("session_id", "question_id", name="uq_session_question"),
        )

        session = relationship("ExamSession", back_populates="answers", foreign_keys=[session_id])
        question = relationship("ExamQuestion", foreign_keys=[question_id])

    class Evaluation(Base):
        __tablename__ = "evaluations"

        id = Column(String(36), primary_key=True, default=generate_uuid)
        session_id = Column(String(36), ForeignKey("exam_sessions.id"), nullable=False, index=True)
        status = Column(String(30), nullable=False, default="EVALUATING")
        report_json = Column(Text, nullable=True)
        created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

        session = relationship("ExamSession", back_populates="evaluations", foreign_keys=[session_id])
else:
    class ExamSession:
        def __init__(self, exam_id: str, user_id: str, status: str = "ACTIVE", id: str = None, started_at: datetime = None, submitted_at: datetime = None):
            self.id = id or generate_uuid()
            self.exam_id = exam_id
            self.user_id = user_id
            self.status = status
            self.started_at = started_at or datetime.now(timezone.utc)
            self.submitted_at = submitted_at
            self.answers = []
            self.evaluations = []

    class SessionAnswer:
        def __init__(self, session_id: str, question_id: str, student_answer: str, id: str = None, updated_at: datetime = None):
            self.id = id or generate_uuid()
            self.session_id = session_id
            self.question_id = question_id
            self.student_answer = student_answer
            self.updated_at = updated_at or datetime.now(timezone.utc)

    class Evaluation:
        def __init__(self, session_id: str, status: str = "EVALUATING", report_json: str = None, id: str = None, created_at: datetime = None):
            self.id = id or generate_uuid()
            self.session_id = session_id
            self.status = status
            self.report_json = report_json
            self.created_at = created_at or datetime.now(timezone.utc)
