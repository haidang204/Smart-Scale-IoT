from typing import Literal
from pydantic import BaseModel

class LegacyWriteDisabledDetail(BaseModel):
    code: Literal["LEGACY_TRANSACTION_DISABLED"]
    retryable: Literal[False]

class LegacyWriteDisabledResponse(BaseModel):
    detail: LegacyWriteDisabledDetail
