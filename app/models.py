from pydantic import BaseModel, ConfigDict, Field

# Characters XML 1.0 cannot carry (control characters, surrogates, non-characters).
XML_SAFE = r"^[^\x00-\x08\x0B\x0C\x0E-\x1F￾￿]*$"

_EMAIL_RE = r"^[^@\s\x00-\x1F]+@[^@\s\x00-\x1F]+\.[^@\s\x00-\x1F]+$"


class CustomerCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={"example": {"name": "Ravi Kumar", "email": "ravi@example.com"}},
    )

    name: str = Field(
        min_length=1, max_length=100, pattern=XML_SAFE, description="Customer display name"
    )
    email: str = Field(max_length=254, pattern=_EMAIL_RE, description="Customer email address")


class CustomerUpdate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {"name": "Ravi Kumar Updated", "email": "ravi.new@example.com"}
        },
    )

    name: str = Field(
        min_length=1, max_length=100, pattern=XML_SAFE, description="Customer display name"
    )
    email: str = Field(max_length=254, pattern=_EMAIL_RE, description="Customer email address")


class Customer(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "id": "C-1001",
                "name": "Asha Rao",
                "email": "asha@example.com",
                "status": "ACTIVE",
            }
        }
    )

    id: str = Field(description="Backend-assigned customer ID, e.g. C-1001")
    name: str = Field(description="Customer display name")
    email: str = Field(description="Customer email address")
    status: str = Field(description="Account status reported by the backend, e.g. ACTIVE")


class CustomerPage(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "items": [
                    {
                        "id": "C-1001",
                        "name": "Asha Rao",
                        "email": "asha@example.com",
                        "status": "ACTIVE",
                    }
                ],
                "total": 42,
                "offset": 0,
                "limit": 20,
            }
        }
    )

    items: list[Customer]
    total: int = Field(description="Total number of matching customers across all pages")
    offset: int = Field(description="Zero-based index of the first item in this page")
    limit: int = Field(description="Maximum items per page as requested")


class _ErrorDetail(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={"example": {"code": "not_found", "message": "Customer not found"}}
    )
    code: str = Field(description="Machine-readable error code")
    message: str = Field(description="Human-readable description")


class ErrorResponse(BaseModel):
    """Standard error envelope returned on 4xx and 5xx responses."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {"error": {"code": "not_found", "message": "Customer not found"}}
        }
    )

    error: _ErrorDetail
