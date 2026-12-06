import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# Ensure blueprints model is loaded before database initialization so tables exist
import pilot.app.backend.blueprints as blueprints_module
from pilot.app.backend.analysis import AnalysisError, analyze_document
from pilot.app.backend.blueprints import ExamBlueprint
from pilot.app.backend.database import get_default_data_dir, get_engine, get_session_factory, init_db
from pilot.app.backend.models import Document, User
from pilot.app.backend.parser import (
    CorruptedDocumentError,
    DocumentParser,
    UnsupportedFormatError,
)

DEMO_USER_EMAIL = "demo_student@example.com"
ALLOWED_DOC_TYPES = {"EXAM_SAMPLE", "LECTURE_NOTE", "SLIDE_DECK"}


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
            except AnalysisError as e:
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

    return app


app = create_app()
