"""Reads the admin-set Instant settings. Without a saved row nothing changes: code prices, no discount, no deduction."""

from dataclasses import replace
from datetime import date

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.instant_rules.rules import InstantRules
from app.instant_settings.models import InstantSetting
from app.pricing import price_book

MIN_PRICE_MINOR, MAX_PRICE_MINOR = 100, 10_000_000


class Price(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_minor: int = Field(ge=MIN_PRICE_MINOR, le=MAX_PRICE_MINOR)
    additional_unit_minor: int | None = Field(default=None, ge=MIN_PRICE_MINOR, le=MAX_PRICE_MINOR)


class Offer(BaseModel):
    """A festival offer shown in the customer app. Display only: it changes no amount."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=300)
    starts_on: date
    ends_on: date
    active: bool = True

    @model_validator(mode="after")
    def _window(self) -> "Offer":
        if self.ends_on < self.starts_on:
            raise ValueError("the offer ends before it starts")
        return self


class InstantSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prices: dict[str, Price] = Field(default_factory=dict)
    rules: InstantRules = Field(default_factory=InstantRules)
    offers: list[Offer] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _known_packages(self) -> "InstantSettings":
        book = {e.package_id: e for e in price_book._all(None)}
        for package_id, price in self.prices.items():
            entry = book.get(package_id)
            if entry is None:
                raise ValueError(f"unknown package {package_id}")
            if (price.additional_unit_minor is None) != (entry.additional_unit_minor is None):
                raise ValueError(f"{package_id}: the additional-bathroom price cannot be added or removed")
        return self


def stored(db: Session) -> tuple[InstantSettings, InstantSetting | None]:
    row = db.get(InstantSetting, 1)
    return (InstantSettings() if row is None else InstantSettings.model_validate(row.data)), row


def price_for(db: Session, package_id: str, version: int) -> price_book.PackagePriceEntry | None:
    """The code price book entry with the admin's amounts over it."""
    entry = price_book.price_for(package_id, version)
    if entry is None:
        return None
    price = stored(db)[0].prices.get(package_id)
    return entry if price is None else replace(
        entry, base_minor=price.base_minor, additional_unit_minor=price.additional_unit_minor)


def book_version(db: Session) -> str:
    row = db.get(InstantSetting, 1)
    if row is None or not row.data.get("prices"):
        return price_book.PRICE_BOOK_VERSION
    return f"{price_book.PRICE_BOOK_VERSION}+s{row.version}"


def discounted(quote: price_book.Quote, discount_minor: int) -> price_book.Quote:
    """The quote with the discount taken off the subtotal, then GST and the 50/50 split recomputed."""
    if discount_minor <= 0:
        return quote
    subtotal = quote.subtotal_minor - discount_minor
    gst = price_book.gst_minor(subtotal, quote.gst_rate_bps)
    advance, balance = price_book.split_minor(subtotal + gst)
    return replace(quote, subtotal_minor=subtotal, gst_minor=gst, total_minor=subtotal + gst,
                   advance_minor=advance, balance_minor=balance)
