import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

# Ensure blueprints and exam models are loaded before database initialization so tables exist
import pilot.app.backend.blueprints as blueprints_module
import pilot.app.backend.exams as exams_module
from pilot.app.backend.analysis import AnalysisError, analyze_document
from pilot.app.backend.blueprints import ExamBlueprint
from pilot.app.backend.database import get_default_data_dir, get_engine, get_session_factory, init_db
from pilot.app.backend.exams import ExamQuestion
from pilot.app.backend.generation import GenerationError, generate_exam_questions
from pilot.app.backend.models import Document, GeneratedExam, User
from pilot.app.backend.parser import (
    CorruptedDocumentError,
    DocumentParser,
    UnsupportedFormatError,
)

DEMO_USER_EMAIL = "demo_student@example.com"
ALLOWED_DOC_TYPES = {"EXAM_SAMPLE", "LECTURE_NOTE", "SLIDE_DECK"}

# In-memory dictionary for pipeline progress indicators (job tracking)
JOB_PROGRESS: Dict[str, Dict[str, Any]] = {}


class DocumentUploadResponse(BaseModel):
    document_id: str
    status: str
    message: str


class DocumentDetailResponse(BaseModel):
    document_id: str
    title: str
    doc_type: str
    status: str
    extracted_char_count: int
    created_at: str


class BlueprintAnalysisResponse(BaseModel):
    blueprint_id: str
    document_id: str
    blueprint: Dict[str, Any]
    created_at: str


class ExamGenerateRequest(BaseModel):
    source_blueprint_id: str
    study_document_ids: Optional[List[str]] = Field(default_factory=list)
    adaptive_mode: Optional[bool] = False


class ExamGenerateResponse(BaseModel):
    job_id: str


class ExamStatusResponse(BaseModel):
    exam_id: str
    status: str
    message: str
    questions_ready: int
    dropped_duplicates: int
    dropped_invalid: int = 0


class ExamQuestionFrontend(BaseModel):
    question_id: str
    sequence_order: int
    question_type: str
    prompt: str
    options: Optional[List[str]] = None
    points: int


class ExamDetailFrontendResponse(BaseModel):
    exam_id: str
    title: str
    total_questions: int
    questions: List[ExamQuestionFrontend]


def get_storage_dir() -> Path:
    base_dir = get_default_data_dir()
    uploads_dir = (base_dir / "uploads").resolve()
    uploads_dir.mkdir(parents=True, exist_ok=True)
    return uploads_dir


def ensure_demo_user(session) -> User:
    user = session.query(User).filter_by(email=DEMO_USER_EMAIL).first()
    if not user:
        user = User(email=DEMO_USER_EMAIL)
        session.add(user)
        session.commit()
        session.refresh(user)
    return user


def run_exam_generation_task(exam_id: str, session_factory):
    try:
        with session_factory() as session:
            exam = session.query(GeneratedExam).filter_by(id=exam_id).first()
            if not exam:
                return

            JOB_PROGRESS[exam_id] = {
                "status": "GENERATING",
                "message": "Pipeline running: generating questions from blueprint...",
                "questions_ready": 0,
                "dropped_duplicates": 0,
                "dropped_invalid": 0,
            }

            blueprint = session.query(ExamBlueprint).filter_by(id=exam.source_blueprint_id).first()
            if not blueprint:
                exam.status = "FAILED"
                session.commit()
                JOB_PROGRESS[exam_id] = {
                    "status": "FAILED",
                    "message": "Source blueprint not found.",
                    "questions_ready": 0,
                    "dropped_duplicates": 0,
                    "dropped_invalid": 0,
                }
                return

            doc = session.query(Document).filter_by(id=blueprint.document_id).first()
            source_text = doc.parsed_text if (doc and doc.parsed_text) else ""

            try:
                blueprint_data = json.loads(blueprint.blueprint_json)
                gen_result = generate_exam_questions(blueprint_data, source_text)
                accepted_questions = gen_result["accepted_questions"]
                dropped_duplicates = gen_result.get("dropped_duplicates", 0)
                dropped_invalid = gen_result.get("dropped_invalid", 0)

                if not accepted_questions:
                    exam.status = "FAILED"
                    session.commit()
                    JOB_PROGRESS[exam_id] = {
                        "status": "FAILED",
                        "message": "All generated questions were rejected as invalid or verbatim duplicates.",
                        "questions_ready": 0,
                        "dropped_duplicates": dropped_duplicates,
                        "dropped_invalid": dropped_invalid,
                    }
                    return

                for idx, q in enumerate(accepted_questions, start=1):
                    q_record = ExamQuestion(
                        question_id=str(uuid.uuid4()),
                        exam_id=exam.id,
                        sequence_order=idx,
                        question_type=q.question_type,
                        prompt=q.prompt,
                        options_json=json.dumps(q.options) if q.options else None,
                        points=int(q.points),
                        correct_option=q.correct_option,
                        model_answer=q.model_answer,
                        topic=q.topic,
                        difficulty=q.difficulty,
                    )
                    session.add(q_record)

                exam.status = "READY"
                session.commit()
                JOB_PROGRESS[exam_id] = {
                    "status": "READY",
                    "message": "Mock exam questions successfully synthesized.",
                    "questions_ready": len(accepted_questions),
                    "dropped_duplicates": dropped_duplicates,
                    "dropped_invalid": dropped_invalid,
                }
            except GenerationError:
                exam.status = "FAILED"
                session.commit()
                JOB_PROGRESS[exam_id] = {
                    "status": "FAILED",
                    "message": "Question generation pipeline failed: schema or parsing error.",
                    "questions_ready": 0,
                    "dropped_duplicates": 0,
                    "dropped_invalid": 0,
                }
            except Exception:
                exam.status = "FAILED"
                session.commit()
                JOB_PROGRESS[exam_id] = {
                    "status": "FAILED",
                    "message": "Question generation pipeline failed unexpectedly.",
                    "questions_ready": 0,
                    "dropped_duplicates": 0,
                    "dropped_invalid": 0,
                }
    except Exception:
        try:
            with session_factory() as session:
                exam = session.query(GeneratedExam).filter_by(id=exam_id).first()
                if exam:
                    exam.status = "FAILED"
                    session.commit()
        except Exception:
            pass
        JOB_PROGRESS[exam_id] = {
            "status": "FAILED",
            "message": "Question generation pipeline encountered an unhandled error.",
            "questions_ready": 0,
            "dropped_duplicates": 0,
            "dropped_invalid": 0,
        }
    finally:
        # Guarantee status never remains GENERATING
        current = JOB_PROGRESS.get(exam_id)
        if current and current.get("status") == "GENERATING":
            JOB_PROGRESS[exam_id] = {
                "status": "FAILED",
                "message": "Question generation job halted prematurely.",
                "questions_ready": 0,
                "dropped_duplicates": 0,
                "dropped_invalid": 0,
            }
            try:
                with session_factory() as session:
                    exam = session.query(GeneratedExam).filter_by(id=exam_id).first()
                    if exam and exam.status == "GENERATING":
                        exam.status = "FAILED"
                        session.commit()
            except Exception:
                pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    db_url = getattr(app.state, "db_url", None) or os.environ.get("DATABASE_URL")
    engine = get_engine(db_url)
    init_db(engine)
    session_factory = get_session_factory(engine)
    app.state.db_engine = engine
    app.state.session_factory = session_factory
    with session_factory() as session:
        ensure_demo_user(session)
    yield
    if hasattr(engine, "dispose"):
        engine.dispose()


def create_app(db_url: Optional[str] = None) -> FastAPI:
    app = FastAPI(
        title="AI-Powered Adaptive Exam Preparation API",
        version="1.0.0",
        lifespan=lifespan,
    )
    if db_url:
        app.state.db_url = db_url

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    parser = DocumentParser()

    @app.post(
        "/api/v1/documents",
        response_model=DocumentUploadResponse,
        status_code=status.HTTP_202_ACCEPTED,
    )
    async def upload_document(
        file: UploadFile = File(...),
        doc_type: str = Form(...),
        title: str = Form(...),
    ):
        if doc_type not in ALLOWED_DOC_TYPES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid doc_type. Allowed types: {sorted(ALLOWED_DOC_TYPES)}",
            )

        session_factory = app.state.session_factory
        with session_factory() as session:
            demo_user = ensure_demo_user(session)
            doc_id = str(uuid.uuid4())

            file_bytes = await file.read()
            safe_filename = Path(file.filename or "document.bin").name
            if not safe_filename:
                safe_filename = "document.bin"

            storage_dir = get_storage_dir()
            target_path = (storage_dir / f"{doc_id}_{safe_filename}").resolve()

            try:
                target_path.relative_to(storage_dir)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid file path.",
                )

            target_path.write_bytes(file_bytes)

            try:
                extraction = parser.parse_bytes(file_bytes, filename_hint=safe_filename)
                doc_status = "PARSED"
                parsed_text = extraction.text
                message = "File accepted for extraction."
            except UnsupportedFormatError as e:
                doc_record = Document(
                    id=doc_id,
                    user_id=demo_user.id,
                    title=title,
                    doc_type=doc_type,
                    storage_path=str(target_path),
                    parsed_text=None,
                    status="FAILED",
                )
                session.add(doc_record)
                session.commit()
                raise HTTPException(
                    status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                    detail=f"Unsupported file format: {e}",
                )
            except CorruptedDocumentError as e:
                doc_status = "FAILED"
                parsed_text = None
                message = f"Extraction failed: {e}"

            doc_record = Document(
                id=doc_id,
                user_id=demo_user.id,
                title=title,
                doc_type=doc_type,
                storage_path=str(target_path),
                parsed_text=parsed_text,
                status=doc_status,
            )
            session.add(doc_record)
            session.commit()

            return DocumentUploadResponse(
                document_id=doc_id,
                status=doc_status,
                message=message,
            )

    @app.get(
        "/api/v1/documents/{document_id}",
        response_model=DocumentDetailResponse,
        status_code=status.HTTP_200_OK,
    )
    def get_document(document_id: str):
        session_factory = app.state.session_factory
        with session_factory() as session:
            doc = session.query(Document).filter_by(id=document_id).first()
            if not doc:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Document '{document_id}' not found.",
                )

            extracted_len = len(doc.parsed_text) if doc.parsed_text else 0
            created_at_str = (
                doc.created_at.isoformat()
                if isinstance(doc.created_at, datetime)
                else str(doc.created_at)
            )
            return DocumentDetailResponse(
                document_id=doc.id,
                title=doc.title,
                doc_type=doc.doc_type,
                status=doc.status,
                extracted_char_count=extracted_len,
                created_at=created_at_str,
            )

    @app.post(
        "/api/v1/documents/{document_id}/analysis",
        response_model=BlueprintAnalysisResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def analyze_document_endpoint(document_id: str):
        session_factory = app.state.session_factory
        with session_factory() as session:
            doc = session.query(Document).filter_by(id=document_id).first()
            if not doc:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Document '{document_id}' not found.",
                )
            if doc.status != "PARSED" or not doc.parsed_text:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Document '{document_id}' has not been parsed successfully.",
                )

            demo_user = ensure_demo_user(session)
            try:
                blueprint_data = analyze_document(doc.parsed_text)
            except AnalysisError:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Document analysis failed due to invalid LLM output or connection issue.",
                ) from None
            except Exception:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Document analysis failed unexpectedly.",
                ) from None

            blueprint_id = str(uuid.uuid4())
            blueprint_record = ExamBlueprint(
                id=blueprint_id,
                document_id=doc.id,
                user_id=demo_user.id,
                blueprint_json=json.dumps(blueprint_data),
            )
            session.add(blueprint_record)
            session.commit()
            session.refresh(blueprint_record)

            created_at_str = (
                blueprint_record.created_at.isoformat()
                if isinstance(blueprint_record.created_at, datetime)
                else str(blueprint_record.created_at)
            )
            return BlueprintAnalysisResponse(
                blueprint_id=blueprint_record.id,
                document_id=blueprint_record.document_id,
                blueprint=blueprint_data,
                created_at=created_at_str,
            )

    @app.get(
        "/api/v1/blueprints/{blueprint_id}",
        response_model=BlueprintAnalysisResponse,
        status_code=status.HTTP_200_OK,
    )
    def get_blueprint_endpoint(blueprint_id: str):
        session_factory = app.state.session_factory
        with session_factory() as session:
            bp = session.query(ExamBlueprint).filter_by(id=blueprint_id).first()
            if not bp:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Blueprint '{blueprint_id}' not found.",
                )
            try:
                parsed_blueprint = json.loads(bp.blueprint_json)
            except Exception:
                parsed_blueprint = {}

            created_at_str = (
                bp.created_at.isoformat()
                if isinstance(bp.created_at, datetime)
                else str(bp.created_at)
            )
            return BlueprintAnalysisResponse(
                blueprint_id=bp.id,
                document_id=bp.document_id,
                blueprint=parsed_blueprint,
                created_at=created_at_str,
            )

    @app.post(
        "/api/v1/exams/generate",
        response_model=ExamGenerateResponse,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def generate_exam_endpoint(
        payload: ExamGenerateRequest,
        background_tasks: BackgroundTasks,
    ):
        session_factory = app.state.session_factory
        with session_factory() as session:
            demo_user = ensure_demo_user(session)
            bp = session.query(ExamBlueprint).filter_by(id=payload.source_blueprint_id).first()
            if not bp:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Source blueprint '{payload.source_blueprint_id}' not found.",
                )

            exam_id = str(uuid.uuid4())
            exam_record = GeneratedExam(
                id=exam_id,
                user_id=demo_user.id,
                source_blueprint_id=payload.source_blueprint_id,
                title="Practice Exam",
                is_adaptive=bool(payload.adaptive_mode),
                status="GENERATING",
            )
            session.add(exam_record)
            session.commit()

            JOB_PROGRESS[exam_id] = {
                "status": "GENERATING",
                "message": "Pipeline queued: generating exam questions...",
                "questions_ready": 0,
                "dropped_duplicates": 0,
                "dropped_invalid": 0,
            }

            background_tasks.add_task(run_exam_generation_task, exam_id, session_factory)
            return ExamGenerateResponse(job_id=exam_id)

    @app.get(
        "/api/v1/exams/{exam_id}/status",
        response_model=ExamStatusResponse,
        status_code=status.HTTP_200_OK,
    )
    def get_exam_status_endpoint(exam_id: str):
        session_factory = app.state.session_factory
        with session_factory() as session:
            exam = session.query(GeneratedExam).filter_by(id=exam_id).first()
            if not exam:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Exam '{exam_id}' not found.",
                )

            progress = JOB_PROGRESS.get(exam_id, {})
            q_count = session.query(ExamQuestion).filter_by(exam_id=exam.id).count()
            exam_status = exam.status
            default_msg = "Mock exam questions successfully synthesized." if exam_status == "READY" else (
                "Exam generation in progress." if exam_status == "GENERATING" else "Exam generation failed."
            )
            msg = progress.get("message", default_msg)
            dropped_dup = progress.get("dropped_duplicates", 0)
            dropped_inv = progress.get("dropped_invalid", 0)

            return ExamStatusResponse(
                exam_id=exam.id,
                status=exam_status,
                message=msg,
                questions_ready=q_count,
                dropped_duplicates=dropped_dup,
                dropped_invalid=dropped_inv,
            )

    @app.get(
        "/api/v1/exams/{exam_id}",
        response_model=ExamDetailFrontendResponse,
        status_code=status.HTTP_200_OK,
    )
    def get_exam_detail_endpoint(exam_id: str):
        session_factory = app.state.session_factory
        with session_factory() as session:
            exam = session.query(GeneratedExam).filter_by(id=exam_id).first()
            if not exam:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Exam '{exam_id}' not found.",
                )

            if exam.status != "READY":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Exam '{exam_id}' is not ready (current status: {exam.status}).",
                )

            questions = (
                session.query(ExamQuestion)
                .filter_by(exam_id=exam.id)
                .order_by(ExamQuestion.sequence_order)
                .all()
            )

            frontend_questions: List[ExamQuestionFrontend] = []
            for q in questions:
                opts = json.loads(q.options_json) if q.options_json else None
                frontend_questions.append(
                    ExamQuestionFrontend(
                        question_id=q.question_id,
                        sequence_order=q.sequence_order,
                        question_type=q.question_type,
                        prompt=q.prompt,
                        options=opts,
                        points=q.points,
                    )
                )

            return ExamDetailFrontendResponse(
                exam_id=exam.id,
                title=exam.title,
                total_questions=len(frontend_questions),
                questions=frontend_questions,
            )

    return app


app = create_app()
