from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app import extractor
from app.deps import require_role
from app.models import Role, User
from app.triage.symptoms import CATALOG

router = APIRouter(prefix="/triage", tags=["triage"])


class ComplaintIn(BaseModel):
    complaint: str = Field(min_length=1, max_length=500)


class Suggestion(BaseModel):
    code: str
    label: str


class SuggestionsOut(BaseModel):
    available: bool  # false: the nurse picks symptoms by hand
    suggestions: list[Suggestion] = []


@router.post("/suggest-symptoms", response_model=SuggestionsOut)
async def suggest_symptoms(
    body: ComplaintIn,
    _user: User = Depends(require_role(Role.NURSE, Role.DOCTOR, Role.ADMIN)),
):
    """Suggestions only: nothing is saved. Send the confirmed codes to /visits/check-in."""
    try:
        codes = await extractor.extract(body.complaint)
    except extractor.ExtractorUnavailable:
        return SuggestionsOut(available=False)
    return SuggestionsOut(
        available=True, suggestions=[Suggestion(code=c, label=CATALOG[c].label) for c in codes]
    )
