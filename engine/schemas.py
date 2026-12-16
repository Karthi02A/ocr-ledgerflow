from __future__ import annotations

from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


VoucherType = Literal[
    "Payment",
    "Receipt",
    "Purchase",
    "Sales",
    "Journal",
    "Contra",
    "Debit Note",
    "Credit Note",
    "Other",
]


class LedgerLineItem(BaseModel):
    particulars: str = Field(default="", description="Item or expense head / ledger name")
    quantity: Optional[float] = Field(default=None, description="Quantity if applicable")
    rate: Optional[float] = Field(default=None, description="Unit rate if applicable")
    amount: float = Field(default=0.0, description="Line amount")
    dr_cr: Literal["Dr", "Cr"] = Field(default="Dr", description="Debit or Credit")


class VoucherData(BaseModel):
    voucher_type: VoucherType = Field(default="Payment", description="Tally voucher type")
    voucher_number: str = Field(default="", description="Voucher / bill / receipt number")
    date: str = Field(default="", description="Normalized date in YYYY-MM-DD format")
    party_ledger: str = Field(default="", description="Primary party or counterparty ledger name")
    account_ledger: str = Field(
        default="",
        description="Cash or Bank ledger used for settlement (e.g. Cash, HDFC Bank)",
    )
    payment_mode: str = Field(
        default="",
        description="Cash, Cheque, UPI, NEFT/RTGS, Credit, etc.",
    )
    reference_number: str = Field(default="", description="Cheque / UTR / invoice reference")
    line_items: list[LedgerLineItem] = Field(default_factory=list)
    subtotal: Optional[float] = Field(default=None)
    tax_amount: Optional[float] = Field(default=None, description="Total GST/tax amount if shown")
    total_amount: float = Field(default=0.0, description="Final total voucher amount")
    amount_in_words: str = Field(default="", description="Amount written in words on voucher")
    narration: str = Field(default="", description="Short description / purpose for Tally narration")
    approved_by: str = Field(default="", description="Signatory / approver name or initials if legible")
    uncertain_fields: list[str] = Field(
        default_factory=list,
        description="List of field names where handwriting was unclear or ambiguous",
    )


class ModelPreset(BaseModel):
    id: str
    name: str
    provider: Literal["openrouter", "ollama", "custom", "gemini", "demo"]
    model_id: str
    supports_vision: bool = True
    input_cost_per_1m: float = 0.0
    output_cost_per_1m: float = 0.0
    notes: str = ""


class ExtractionRequestConfig(BaseModel):
    model_preset_id: str
    custom_model_id: Optional[str] = None
    custom_base_url: Optional[str] = None
    api_key: Optional[str] = None
    temperature: float = 0.0
    max_tokens: int = 2048
    two_stage_ocr_model: Optional[str] = None


class ExtractionResult(BaseModel):
    run_id: str
    voucher_id: str
    model_id: str
    model_name: str
    provider: str
    extracted: Optional[VoucherData] = None
    raw_response: str = ""
    error: Optional[str] = None
    latency_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    created_at: str = ""


class FieldScore(BaseModel):
    field: str
    expected: Any
    actual: Any
    score: float  # 0.0 to 1.0
    match_type: str
    passed: bool


class EvaluationResult(BaseModel):
    run_id: str
    voucher_id: str
    model_name: str
    model_id: str
    overall_accuracy: float  # 0 to 100
    critical_amount_accuracy: float  # 0 to 100 (date + total_amount + party)
    field_scores: list[FieldScore]
    latency_ms: float
    estimated_cost_usd: float
    input_tokens: int
    output_tokens: int
