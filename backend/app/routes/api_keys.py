import secrets

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.auth import get_current_user, hash_api_key
from app.dependencies import get_db
from app.models.database import DBAPIKey, DBSchemaMark, DBUser
from app.models.schemas import APIKeyResponse, CreateKeyRequest
from app.routes.code import BodyLimitRoute

router = APIRouter(prefix="/api-keys", tags=["API Keys"], route_class=BodyLimitRoute)


@router.get("", response_model=list[APIKeyResponse])
def get_api_keys(
    db: Session = Depends(get_db),
    current_user: DBUser = Depends(get_current_user),
):
    """List every API key."""
    keys = db.query(DBAPIKey).all()

    return [
        APIKeyResponse(
            id=str(k.id),
            prefix=k.prefix,
            name=k.name,
            created_at=k.created_at.isoformat(),
            user_id=k.user_id,
        )
        for k in keys
    ]


@router.post("")
def create_api_key(
    req: CreateKeyRequest,
    db: Session = Depends(get_db),
    current_user: DBUser = Depends(get_current_user),
):
    """Create a new API key associated with the authenticated user."""
    random_hex = secrets.token_hex(16)
    raw_key = f"zp_live_{random_hex}"

    # Calculate masked prefix
    prefix = f"{raw_key[:12]}...{raw_key[-5:]}"

    new_key = DBAPIKey(
        hashed_key=hash_api_key(raw_key),
        prefix=prefix,
        name=req.name,
        user_id=current_user.id,
    )
    db.add(new_key)
    db.commit()
    db.refresh(new_key)

    # Opaque Token Generation: the raw_key is returned ONLY ONCE upon creation.
    return {
        "status": "success",
        "raw_key": raw_key,
        "key": {
            "id": str(new_key.id),
            "prefix": new_key.prefix,
            "name": new_key.name,
            "created_at": new_key.created_at.isoformat(),
            "user_id": new_key.user_id,
        },
    }


@router.delete("/{key_id}")
def revoke_api_key(
    key_id: int,
    db: Session = Depends(get_db),
    current_user: DBUser = Depends(get_current_user),
):
    """Revoke an API key."""
    key_item = db.query(DBAPIKey).filter(DBAPIKey.id == key_id).first()
    if not key_item:
        raise HTTPException(
            status_code=404, detail="API Key ID not found in database"
        )

    # DEFAULT_ADMIN_KEY is still in the environment, and the next start would bring it back.
    db.merge(DBSchemaMark(name=f"revoked:{key_item.hashed_key}"))
    db.delete(key_item)
    db.commit()
    return {
        "status": "success",
        "message": f"API key {key_id} revoked successfully",
    }

