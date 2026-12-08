"""The OrderRequest schema: what Desk extracts from a customer email (Challenge 3).

One Pydantic model is the single source of truth for both
  - the JSON schema sent to the model (structured-output mode constrains the reply to it), and
  - validation of what comes back (including rules the schema language can't express, like quantity > 0).

How multi-intent emails are represented (explicit, by design):
  - `intents` lists EVERY request in the email, most important first, no duplicates.
  - `primary_intent` is the main request and must equal intents[0].
  - Each line item has an `action` ("order" or "return"), so "return these and send the bigger size instead"
    becomes one return line and one order line in the same OrderRequest.
  - Line items are only products the customer wants to order or return; products merely mentioned in a
    status question or complaint are not line items (they belong in `summary`).
"""
import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Intent = Literal["order", "status", "complaint", "return", "other"]
Urgency = Literal["low", "normal", "high"]
Action = Literal["order", "return"]

SKU_PATTERN = re.compile(r"^MS-[A-Z]{3}-\d{4}$")
ORDER_ID_PATTERN = re.compile(r"^MS-?(\d{5})$")


class LineItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Action = Field(description="'order' if the customer wants to buy this item, 'return' if they want to send it back.")
    sku: str | None = Field(description="The Meridian SKU exactly as written in the email (format MS-XXX-0000). "
                                        "null when the email does not state a SKU. Never infer or guess a SKU from a description.")
    description: str = Field(description="The product in the customer's own words (or the catalog name if that is all they wrote).")
    quantity: float = Field(description="Quantity as a number, converted from words if needed ('two dozen' -> 24). Must be greater than 0.")
    unit: str = Field(description="Unit as stated or clearly implied, e.g. each, box, pair, set, metre, coil, can.")

    @field_validator("sku")
    @classmethod
    def sku_format(cls, v):
        if v is not None and not SKU_PATTERN.match(v):
            raise ValueError(f"SKU {v!r} is not in Meridian format MS-XXX-0000; use null if the email gives no SKU")
        return v

    @field_validator("quantity")
    @classmethod
    def positive_quantity(cls, v):
        if v <= 0:
            raise ValueError("quantity must be greater than 0")
        return v


class OrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer: str = Field(description="The customer's company name, from the signature or sender.")
    intents: list[Intent] = Field(description="Every request in the email, most important first, no duplicates. "
                                              "order = wants to buy or reorder; status = asks where an order is or when it arrives; "
                                              "complaint = reports a problem (damage, wrong item, delay, overcharge); "
                                              "return = wants to send items back or get a refund for them; "
                                              "other = anything else (quotes, credit terms, cancellations, general questions). "
                                              "Questions that are part of a request (price, stock, dispatch date, invoice or "
                                              "paperwork for an order; the process or fee for a return) belong to that request "
                                              "and are not a separate 'other' intent.")
    primary_intent: Intent = Field(description="The main request. Must be the same as the first entry of intents.")
    line_items: list[LineItem] = Field(description="Products the customer wants to order or return. Empty if none.")
    order_refs: list[str] = Field(description="Meridian order IDs mentioned in the email, written as MS-12345.")
    requested_date: date | None = Field(description="The date the customer needs the goods or a resolution by, as YYYY-MM-DD. "
                                                    "Resolve relative dates ('by Friday') using the email's Date header. null if none. "
                                                    "A deadline for a reply, quote, update or confirmation ('please reply by tomorrow', "
                                                    "'I need an update by end of day') is NOT a requested date: use null.")
    urgency: Urgency = Field(description="high if urgent, ASAP, production stopped or escalating; low if the customer says there is no rush; otherwise normal.")
    confidence: float = Field(description="Your confidence from 0 to 1 that this extraction is correct and complete. Lower it for vague or ambiguous emails.")
    summary: str = Field(description="One sentence: what the customer wants.")

    @field_validator("order_refs")
    @classmethod
    def normalise_order_ids(cls, refs):
        out = []
        for ref in refs:
            m = ORDER_ID_PATTERN.match(ref.strip().upper())
            if not m:
                raise ValueError(f"order reference {ref!r} is not a Meridian order ID (MS-12345)")
            out.append(f"MS-{m.group(1)}")
        return out

    @field_validator("confidence")
    @classmethod
    def confidence_range(cls, v):
        if not 0 <= v <= 1:
            raise ValueError("confidence must be between 0 and 1")
        return v

    @model_validator(mode="after")
    def intents_consistent(self):
        if not self.intents:
            raise ValueError("intents must contain at least one intent")
        if len(set(self.intents)) != len(self.intents):
            raise ValueError("intents must not contain duplicates")
        if self.primary_intent != self.intents[0]:
            raise ValueError(f"primary_intent ({self.primary_intent}) must equal the first entry of intents ({self.intents[0]})")
        return self


def order_request_json_schema():
    """JSON schema for structured-output mode (every object closed with additionalProperties: false)."""
    return OrderRequest.model_json_schema()
