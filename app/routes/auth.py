from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from ..database import get_db
from ..models.entities import User, UserRole
from ..utils.security import create_token, hash_password, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])


class TokenRequest(BaseModel):
    user_id: str
    password: str = Field(min_length=12)


class RegistrationRequest(BaseModel):
    user_id: str = Field(min_length=3, max_length=100)
    password: str = Field(min_length=12)


@router.post("/register", status_code=status.HTTP_201_CREATED)
def register_customer(body: RegistrationRequest, db: Session = Depends(get_db)):
    if db.get(User, body.user_id) is not None:
        raise HTTPException(status_code=409, detail="Account already exists")
    user = User(id=body.user_id, role=UserRole.CUSTOMER, password_hash=hash_password(body.password))
    db.add(user)
    db.commit()
    return {"id": user.id, "role": user.role.value}


@router.post("/token")
def issue_token(body: TokenRequest, db: Session = Depends(get_db)):
    user = db.get(User, body.user_id)
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid user ID or password")
    return {"access_token": create_token(user.id, user.role.value), "token_type": "bearer"}
