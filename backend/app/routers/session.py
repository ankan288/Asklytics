from fastapi import APIRouter, Depends, HTTPException, status
from app.models.request_models import CreateSessionRequest
from app.models.response_models import SessionResponse
from app.services import session_service
from app.database.connection import assert_datasource_access
from app.middleware.auth import get_current_user

router = APIRouter(prefix="/sessions", tags=["sessions"])


@router.post("", response_model=SessionResponse)
def create_session(
    body: CreateSessionRequest,
    user_id: str = Depends(get_current_user),
):
    try:
        assert_datasource_access(body.datasource_id, user_id)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))

    sid = session_service.create_session(body.datasource_id, user_id=user_id)
    return SessionResponse(session_id=sid)


@router.delete("/{session_id}")
def delete_session(
    session_id: str,
    user_id: str = Depends(get_current_user),
):
    try:
        session_service.delete_session(session_id, user_id=user_id)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    return {"status": "deleted"}
