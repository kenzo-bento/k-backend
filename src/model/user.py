from pydantic import BaseModel, EmailStr, field_validator, Field
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

class User(BaseModel):
    user_id: int
    email : EmailStr
    name: str
    timezone: str = "UTC"


class UserCreate(BaseModel):
    name: str
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Invalid timezone")
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, password: str) -> str:
        if not password.strip():
            raise ValueError("Password cannot be blank or whitespace")
        return password
    
class UserHashed(BaseModel):
    user_id : int
    email : EmailStr
    name: str
    hash : str
    timezone: str = "UTC"