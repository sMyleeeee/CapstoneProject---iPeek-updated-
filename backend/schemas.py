from datetime import datetime
from typing import Optional

from pydantic import BaseModel, EmailStr, Field, field_validator

from models import RoleEnum, StatusEnum


# ---------- Shared email normalization ----------
# Any schema needing an "email" field inherits from this instead of
# BaseModel directly. Lowercases + strips whitespace so
# "SomeOne@isatu.edu.ph" and "someone@isatu.edu.ph" are always treated
# as the same address — before they ever reach a route or the DB.

class _EmailNormalizedBase(BaseModel):
    email: EmailStr

    @field_validator("email")
    @classmethod
    def _normalize_email(cls, v: str) -> str:
        return v.strip().lower()


# ---------- Users / Auth ----------

class UserCreate(_EmailNormalizedBase):
    # NO password field — the password is generated server-side (after OTP
    # verification) and emailed to the user. A client-sent "password" is
    # ignored (Pydantic's default extra="ignore").
    fullname: str
    department: Optional[str] = None
    # Required, no default: registration must carry an explicit acceptance.
    # Missing (422 from FastAPI) or false (422 from the validator below).
    accepted_terms: bool
    # No username field — the institutional email becomes the username
    # server-side. No role field — derived from the email domain.

    @field_validator("accepted_terms")
    @classmethod
    def _must_accept_terms(cls, v: bool) -> bool:
        if not v:
            raise ValueError("You must accept the terms to register.")
        return v


class UserOut(BaseModel):
    id: int
    username: str
    email: EmailStr
    fullname: str
    role: RoleEnum
    department: Optional[str] = None
    contact: Optional[str] = None
    is_active: bool = True
    # Derived from users.department, not a column: the canonical college
    # this account belongs to (null for librarians and for department
    # text that matches no canonical college). Filled in by /auth/me.
    college_id: Optional[int] = None
    college_code: Optional[str] = None
    # Frontend hint only, filled in by /auth/me: students land on the
    # repository prompt ("ask"), librarians on their dashboard.
    landing: Optional[str] = None

    class Config:
        from_attributes = True


class AdminUserCreate(_EmailNormalizedBase):
    """Librarian-created account. NO password field (generated server-side)
    and NO role field — role is derived from the email domain, same as the
    OTP self-registration flow."""
    fullname: str
    department: Optional[str] = None


class AdminUserOut(BaseModel):
    """Returned ONCE at creation: the plaintext generated password is only
    in this response — never logged, never emailed, never retrievable again."""
    user: UserOut
    generated_password: str


class UserUpdate(BaseModel):
    # Email is accepted for backward compatibility but can never be changed
    # (see update_me) — sending a different one is a 400.
    fullname: str
    email: Optional[EmailStr] = None
    contact: Optional[str] = None
    department: Optional[str] = None


class ChangePasswordOTPRequest(BaseModel):
    """Logged-in step 1: prove the current password, then receive a code at
    the account's own institutional email."""
    current_password: str


class ChangePasswordConfirm(BaseModel):
    """Logged-in step 2: current password + code + new password. `otp` is
    optional so an omitted/blank code maps to the stable `otp_required`
    reason instead of a generic 422."""
    current_password: str
    new_password: str
    otp: Optional[str] = None


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: RoleEnum
    fullname: str


# ---------- OTP registration ----------

class OTPRequest(_EmailNormalizedBase):
    pass


class OTPVerify(_EmailNormalizedBase):
    code: str


# ---------- Self-service password reset (email OTP) ----------

class PasswordResetRequest(_EmailNormalizedBase):
    """Step 1: ask for a reset code. The response is always generic."""


class PasswordResetConfirm(_EmailNormalizedBase):
    """Step 2: verify the code; a new password is generated and emailed."""
    code: str


# ---------- Research ----------

class CollegeRefOut(BaseModel):
    """Just enough to identify a college (no counts)."""
    id: int
    code: str
    name: str


class ResearchOut(BaseModel):
    id: int
    title: str
    year: Optional[int] = None
    authors: str
    department: str
    college_id: Optional[int] = None
    abstract: Optional[str] = None
    source_stem: str
    status: StatusEnum
    feedback_note: Optional[str] = None
    public_pdf_consent: bool = False
    student_id: int
    created_at: datetime

    class Config:
        from_attributes = True


class ResearchDetailOut(ResearchOut):
    """Single-paper detail plus the reader gate the frontend needs.

    `page_count` is only filled when the caller may use the view-only
    reader. `college` is the resolved {id, code, name} when the row has a
    college_id, null otherwise. No storage key or signed URL is ever part of
    this shape.
    """
    college: Optional[CollegeRefOut] = None
    can_view_pdf: bool
    pdf_block_reason: Optional[str] = None
    page_count: Optional[int] = None


class ReaderInfoOut(BaseModel):
    page_count: int
    width: int
    height: int
    watermark: bool = True


class ValidateResearch(BaseModel):
    approve: bool
    feedback_message: Optional[str] = None


# ---------- Repository browse filters ----------

class CollegeFilterOut(CollegeRefOut):
    """One canonical college plus how many APPROVED papers it holds.

    Every seeded college is listed (count 0 included) so the filter UI is
    stable before anything is approved.
    """
    count: int = 0


class RepositoryFiltersOut(BaseModel):
    years: list[int]              # approved papers' years, newest first
    latest_year: Optional[int] = None
    colleges: list[CollegeFilterOut]
    # The caller's own college (the full object, so the frontend can pre-select
    # it without a lookup), or null for librarians / an unresolved department.
    user_college: Optional[CollegeRefOut] = None


class RepositoryStatusOut(BaseModel):
    """Dashboard health card for the librarian view."""
    status: str                            # "ok" | "degraded"
    approved: int
    pending: int
    returned: int
    chunks_indexed: Optional[int] = None   # null when Chroma is unreadable
    message: str


class UploadPreviewOut(BaseModel):
    preview_id: str
    warnings: list
    has_warnings: bool
    resubmission: bool
    ai_metadata: dict
    source: str
    filename: str


class UploadConfirmIn(BaseModel):
    preview_id: str
    final_values: dict
    # Required, no default — the API must reject a confirm that omits the
    # author's explicit public-PDF choice (422 from FastAPI).
    public_pdf_consent: bool


# ---------- Feedback ----------

class FeedbackOut(BaseModel):
    id: int
    research_id: int
    librarian_id: int
    message: str
    created_at: datetime

    class Config:
        from_attributes = True


# ---------- Notifications ----------

class NotificationOut(BaseModel):
    id: int
    research_id: Optional[int] = None   # null once the paper is deleted
    message: str
    status: str                          # "unread" | "read"
    created_at: datetime

    class Config:
        from_attributes = True


class NotificationListOut(BaseModel):
    """`unread_count` covers ALL of the caller's rows, not just the page
    returned in `items`, so the bell badge stays correct when a limit is
    applied."""
    unread_count: int
    items: list[NotificationOut]


# ---------- Dashboard ----------

class DashboardStats(BaseModel):
    total_research: int
    approved_research: int
    ongoing_research: int
    rejected_research: int
    total_users: int


# ---------- AI ----------

class AIAnalysisOut(BaseModel):
    id: int
    research_id: int
    summary: Optional[str] = None
    similar_studies: Optional[str] = None
    research_gaps: Optional[str] = None

    class Config:
        from_attributes = True


class RefineIn(BaseModel):
    query: str
    target: str  # "similarity" | "summary" | "gap" | "imrad"


class AnalysisSource(BaseModel):
    title: str
    authors: str
    year: str | int | None = None
    college: str
    pages: list
    research_id: int | None = None
    source_stem: str | None = None
    abstract: str | None = None


class AnalysisOut(BaseModel):
    result: str
    sources: list[AnalysisSource]


class ImradSectionsOut(BaseModel):
    """The four plain-text IMRaD sections. Unsupported ones say
    "Not stated in the paper." — never invented content."""

    introduction: str
    methods: str
    results: str
    discussion: str


class ImradOut(BaseModel):
    """Cached-or-generated IMRaD summary of ONE approved paper."""

    status: str = "ready"
    cached: bool
    imrad: ImradSectionsOut
    generated_at: str


# ---------- Repository Q&A (bounded context, cited) ----------

class AskTurn(BaseModel):
    query: str = Field(min_length=1, max_length=1500)
    answer: str = Field(max_length=2000)
    research_ids: list[int] = Field(default_factory=list, max_length=12)


class AskIn(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    college_id: Optional[int] = None
    year: Optional[int] = None
    context: list[AskTurn] = Field(default_factory=list, max_length=4)

    @field_validator("query")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("query must not be blank")
        return v


class AskCitationOut(BaseModel):
    n: int
    research_id: int
    title: str
    authors: str
    year: Optional[int] = None
    college: str
    pages: list[int]
    snippet: str
    score: float


class AskTableRowOut(BaseModel):
    research_id: int
    title: str
    authors: str
    year: Optional[int] = None
    college: str
    # Excerpt number in the answer, kept stable when rows are sorted by score.
    citation_n: int
    score: float
    summary: str
    gap: str
    recommendation: str


class AskTableOut(BaseModel):
    columns: list[str] = Field(default_factory=lambda: ["summary", "gap", "recommendation"])
    rows: list[AskTableRowOut] = Field(default_factory=list)


class AskOut(BaseModel):
    answer: Optional[str] = None
    # Stable outcome code: "answered", "no_relevant_research",
    # "insufficient_evidence" or "partial".
    status: str = "answered"
    # Human wording for the outcome (safe to show verbatim).
    message: str = ""
    found: bool
    citations: list[AskCitationOut]
    resolved_query: str = ""
    clarification_needed: bool = False
    topic_changed: bool = False
    # Queries actually used for retrieval (original first, then rewrites).
    search_queries: list[str] = Field(default_factory=list)
    # Per-paper SUMMARY / GAP / RECOMMENDATION comparison, sorted by score.
    # null when the strict JSON could not be built after one retry.
    table: Optional[AskTableOut] = None
    table_notice: Optional[str] = None
    # True when the table was intentionally not requested because this was a
    # same-topic follow-up. A skipped table is never a "partial" answer.
    table_skipped: bool = False
    disclaimer: str = ""


class AskLibrarianOut(AskOut):
    """Librarian responses add the opt-in evaluation handle; students never
    receive these fields."""
    eval_token: Optional[str] = None
    eval_available: bool = False


class AskEvaluateIn(BaseModel):
    eval_token: str = Field(min_length=1, max_length=200)


class AskEvaluationOut(BaseModel):
    status: str
    faithfulness: Optional[float] = None
    answer_relevancy: Optional[float] = None
    judge: str = "AI-judged"
    model: str
    evaluated_at: str


class AskEvaluationSummaryMetric(BaseModel):
    mean: Optional[float] = None
    min: Optional[float] = None
    max: Optional[float] = None


class AskEvaluationSummaryOut(BaseModel):
    count: int = 0
    faithfulness: AskEvaluationSummaryMetric = Field(
        default_factory=AskEvaluationSummaryMetric
    )
    answer_relevancy: AskEvaluationSummaryMetric = Field(
        default_factory=AskEvaluationSummaryMetric
    )
