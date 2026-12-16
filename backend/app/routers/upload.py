import os
import json
from typing import Optional
from fastapi import APIRouter, UploadFile, File, Form, HTTPException, Depends
from app.models.response_models import UploadResponse
from app.services import csv_service
from app.services.security import sanitize_error_message
from app.middleware.auth import get_current_user

router = APIRouter(prefix="/upload", tags=["upload"])

MAX_FILE_SIZE = 25 * 1024 * 1024  # 25 Megabytes


def _validate_csv_upload(file: UploadFile, content: bytes) -> str:
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing file name.")

    base_name = os.path.basename(file.filename)
    if ".." in base_name or "/" in base_name or "\\" in base_name:
        raise HTTPException(status_code=400, detail="Invalid filename format.")

    if not base_name.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Invalid file type. Only standard .csv files are supported.")

    if file.content_type and not any(t in file.content_type.lower() for t in ["csv", "text/plain", "octet-stream", "excel"]):
        raise HTTPException(status_code=400, detail="MIME type rejected. Expected text/csv format.")

    if len(content) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail=f"File too large. Maximum supported size is {MAX_FILE_SIZE // (1024 * 1024)} MB.")

    if b"\x00" in content[:1024]:
        raise HTTPException(status_code=400, detail="Corrupted file format: Binary characters detected in CSV text.")

    return base_name


def _parse_overrides(type_overrides: Optional[str]) -> Optional[dict]:
    if not type_overrides:
        return None
    try:
        parsed = json.loads(type_overrides)
        if not isinstance(parsed, dict):
            raise ValueError("type_overrides must be a JSON object")
        return {str(k): str(v) for k, v in parsed.items()}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid type_overrides JSON: {e}")


@router.post("/preview")
async def preview_csv(
    file: UploadFile = File(...),
    locale: str = Form("auto"),
    type_overrides: Optional[str] = Form(None),
    user_id: str = Depends(get_current_user),
):
    """Preview inferred column types, normalized sample rows, and warnings before import."""
    content = await file.read()
    _validate_csv_upload(file, content)
    overrides = _parse_overrides(type_overrides)
    try:
        return csv_service.preview_csv(content, locale=locale, type_overrides=overrides)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=sanitize_error_message(str(e)))


@router.post("/csv", response_model=UploadResponse)
async def upload_csv(
    file: UploadFile = File(...),
    locale: str = Form("auto"),
    type_overrides: Optional[str] = Form(None),
    user_id: str = Depends(get_current_user),
):
    content = await file.read()
    base_name = _validate_csv_upload(file, content)
    overrides = _parse_overrides(type_overrides)

    try:
        result = await csv_service.process_csv(
            content,
            base_name,
            user_id=user_id,
            locale=locale,
            type_overrides=overrides,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=sanitize_error_message(str(e)))
    except Exception:
        raise HTTPException(status_code=500, detail=sanitize_error_message("CSV parsing and ingestion failed."))

    return UploadResponse(
        datasource_id=result["datasource_id"],
        table_name=result["table_name"],
        columns=result["schema"],
        row_count=result.get("row_count", 0),
        warnings=result.get("warnings", []),
        preview_rows=result.get("preview_rows", []),
    )


@router.get("/files")
async def list_my_uploads(user_id: str = Depends(get_current_user)):
    """List only CSV datasets uploaded by the authenticated account."""
    return {"files": csv_service.list_uploaded_files(user_id=user_id)}
