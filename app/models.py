from pydantic import BaseModel, ConfigDict, Field

# Characters XML 1.0 cannot carry (control characters, surrogates, non-characters).
XML_SAFE = r"^[^\x00-\x08\x0B\x0C\x0E-\x1F￾￿]*$"


class CustomerCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100, pattern=XML_SAFE)
    email: str = Field(max_length=254, pattern=r"^[^@\s\x00-\x1F]+@[^@\s\x00-\x1F]+\.[^@\s\x00-\x1F]+$")


class Customer(BaseModel):
    id: str
    name: str
    email: str
    status: str
