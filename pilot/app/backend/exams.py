from datetime import datetime, timezone
import uuid

try:
    from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text
    from sqlalchemy.orm import relationship
    from pilot.app.backend.models import Base
    HAVE_SQLALCHEMY = True
except ImportError:
    HAVE_SQLALCHEMY = False
    Base = object


def generate_uuid() -> str:
    return str(uuid.uuid4())


if HAVE_SQLALCHEMY and Base is not None:
    class ExamQuestion(Base):
        __tablename__ = "exam_questions"

        question_id = Column(String(36), primary_key=True, default=generate_uuid)
        exam_id = Column(String(36), ForeignKey("generated_exams.id"), nullable=False, index=True)
        sequence_order = Column(Integer, nullable=False)
        question_type = Column(String(30), nullable=False)
        prompt = Column(Text, nullable=False)
        options_json = Column(Text, nullable=True)
        points = Column(Integer, nullable=False, default=10)
        correct_option = Column(String(255), nullable=True)
        model_answer = Column(Text, nullable=True)
        topic = Column(String(100), nullable=True)
        difficulty = Column(String(20), nullable=True)
        created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

        exam = relationship("GeneratedExam", foreign_keys=[exam_id])
else:
    class ExamQuestion:
        def __init__(
            self,
            exam_id: str,
            sequence_order: int,
            question_type: str,
            prompt: str,
            options_json: str = None,
            points: int = 10,
            correct_option: str = None,
            model_answer: str = None,
            topic: str = None,
            difficulty: str = None,
            question_id: str = None,
            created_at: datetime = None,
        ):
            self.question_id = question_id or generate_uuid()
            self.exam_id = exam_id
            self.sequence_order = sequence_order
            self.question_type = question_type
            self.prompt = prompt
            self.options_json = options_json
            self.points = points
            self.correct_option = correct_option
            self.model_answer = model_answer
            self.topic = topic
            self.difficulty = difficulty
            self.created_at = created_at or datetime.now(timezone.utc)
