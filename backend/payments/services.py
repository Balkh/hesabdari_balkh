from datetime import date as date_class
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from accounting.models import Account
from accounting.services import _as_date, post_journal, reverse_journal
from core.dates import gregorian_to_jalali
from core.idempotency import DuplicateOperationError, IdempotencyRecord, bounded_reference, idempotent_operation
from core.money import normalize_rate, quantize_half_up
from currencies.models import Currency
from documents.services import next_document_number
from parties.models import Party
from parties.services import PartyValidationError, resolve_party as resolve_party_frozen
from party_ledger.services import attribute_journal_line
from fiscal_periods.services import assert_posting_date_open
from allocations.models import CustomerAllocation
from security.models import AuditAction
from security.services import record_audit_event

from .models import Payment, PaymentPurpose, CrossCurrencySettlement, CrossCurrencySettlementStatus


class PaymentValidationError(ValueError):
    pass


CASH_ACCOUNT = "1110"
PURPOSE_ACCOUNTS = {
    PaymentPurpose.RECEIVABLE: "1310",
    PaymentPurpose.CUSTOMER_CREDIT: "2200",
}
OPERATION = "payment.create"


def _actor(user):
    if user is None:
        return None
    if not getattr(user, "is_authenticated", False):
        raise PaymentValidationError("Authorization required to create a payment.")
    return user


def _resolve_party(ref):
    try:
        party = resolve_party_frozen(ref)
    except PartyValidationError as exc:
        raise PaymentValidationError(str(exc)) from exc
    if not party.is_customer:
        raise PaymentValidationError("Party is not a customer.")
    if not party.is_active:
        raise PaymentValidationError("Customer is not active.")
    return party


def _resolve_currency(ref):
    if isinstance(ref, Currency) and ref.pk is not None:
        return ref
    if isinstance(ref, str) and ref:
        found = Currency.objects.filter(code=ref).first()
        if found is not None:
            return found
    raise PaymentValidationError("Currency does not exist.")


def _amount(value):
    try:
        amount = quantize_half_up(Decimal(str(value)), 2)
    except (InvalidOperation, TypeError, ValueError, ArithmeticError) as exc:
        raise PaymentValidationError("Amount must be a valid positive number.") from exc
    if not amount.is_finite() or amount <= 0:
        raise PaymentValidationError("Amount must be greater than zero.")
    return amount


def _snapshot(payment):
    return {
        "id": payment.pk,
        "document_number": payment.document_number,
        "party_id": payment.party_id,
        "party_name": payment.party.name,
        "payment_date": payment.payment_date.isoformat(),
        "currency": payment.currency.code,
        "amount": str(payment.amount),
        "purpose": payment.purpose,
        "journal_entry_id": payment.journal_entry_id,
        "description": payment.description,
        "reference": payment.reference,
    }


def _fingerprint(*, party, payment_date, currency, amount, purpose, description, reference, number):
    return "|".join([
        str(party.pk), str(payment_date), str(currency.pk), str(amount),
        str(purpose), description, reference, number,
    ])


def _retry(key, fingerprint, *, actor, obligation, rate, rate_date, allow_unvalued_foreign):
    record = IdempotencyRecord.objects.get(key=key)
    stored = record.response_body or {}
    if record.operation != OPERATION or stored.get("fingerprint") != fingerprint:
        raise PaymentValidationError("This idempotency key was used for a different payment.")
    payment_id = stored.get("payment_id")
    if not payment_id:
        raise DuplicateOperationError("Original payment is still in progress; retry.")
    payment = Payment.objects.select_related("journal_entry", "party", "currency").get(pk=payment_id)
    journal = payment.journal_entry
    # Also match the immutable accounting inputs omitted by the legacy fingerprint.
    if payment.currency.is_base:
        rate = 1 if rate is None else rate
        rate_date = payment.payment_date if rate_date is None else rate_date
    try:
        expected_rate = normalize_rate(rate) if rate is not None else None
        expected_day = _as_date(rate_date, "rate_date") if rate_date is not None else None
    except (ArithmeticError, TypeError, ValueError) as exc:
        raise PaymentValidationError("Invalid exchange rate or rate date.") from exc
    if (journal.created_by_id != getattr(actor, "pk", None)
            or journal.rate != expected_rate or journal.rate_date != expected_day
            or (expected_rate is None and not allow_unvalued_foreign)
            or not journal.lines.filter(account=obligation, credit=payment.amount).exists()):
        raise PaymentValidationError("This idempotency key was used for a different payment.")
    return payment


@transaction.atomic
def create_payment(*, party, payment_date, currency, amount, purpose=PaymentPurpose.RECEIVABLE,
                   description="", reference="", user=None, document_number=None,
                   rate=None, rate_date=None, idempotency_key=None,
                   credit_account_code=None, allow_unvalued_foreign=False):
    """Record one customer cash receipt without invoice allocation.

    RECEIVABLE posts Dr 1110 / Cr 1310. CUSTOMER_CREDIT posts Dr 1110 / Cr 2200.
    Invoice allocation is deliberately out of scope for this phase.
    """
    actor = _actor(user)
    party = _resolve_party(party)
    currency = _resolve_currency(currency)
    if not currency.is_active:
        raise PaymentValidationError("Currency is not active.")
    payment_day = _as_date(payment_date, "payment_date") if not isinstance(payment_date, date_class) else payment_date
    amount = _amount(amount)
    if purpose not in PaymentPurpose.values:
        raise PaymentValidationError("Invalid payment purpose.")
    description = str(description).strip()
    reference = str(reference).strip()
    if document_number is not None:
        if not isinstance(document_number, str) or not document_number.strip():
            raise PaymentValidationError("Document number is required.")
        document_number = document_number.strip()
    year = int(gregorian_to_jalali(payment_day).split("/")[0])
    cash = Account.objects.get(code=CASH_ACCOUNT)
    if credit_account_code is not None:
        if purpose != PaymentPurpose.RECEIVABLE:
            raise PaymentValidationError("Cross-currency settlement payments must use RECEIVABLE purpose.")
        obligation = Account.objects.get(code=str(credit_account_code))
    else:
        obligation = Account.objects.get(code=PURPOSE_ACCOUNTS[purpose])
    if not cash.is_active or not cash.is_posting or not obligation.is_active or not obligation.is_posting:
        raise PaymentValidationError("Payment accounts are not usable for posting.")

    fingerprint = _fingerprint(party=party, payment_date=payment_day, currency=currency,
                               amount=amount, purpose=purpose, description=description,
                               reference=reference, number=document_number or "")
    if idempotency_key is not None:
        try:
            with idempotent_operation(key=idempotency_key, operation=OPERATION) as record:
                with transaction.atomic():
                    # Automatic numbers belong to the reserved operation, not its input.
                    document_number = document_number or next_document_number("PMT", year)
                    entry = post_journal(
                        number=next_document_number("JE", year),
                        posting_date=payment_day,
                        description=description or f"Customer payment {document_number}",
                        lines=[
                            {"account": cash, "debit": amount, "description": "Customer cash receipt", "reference": reference or document_number},
                            {"account": obligation, "credit": amount, "description": "Customer payment", "reference": reference or document_number},
                        ], source_type="PAYMENT", source_id=document_number,
                        currency=currency, rate=rate, rate_date=rate_date,
                        created_by=actor, idempotency_key=bounded_reference(f"{idempotency_key}:journal"),
                        allow_unvalued_foreign=allow_unvalued_foreign,
                    )
                    if credit_account_code is None:
                        party_line = entry.lines.get(account=obligation)
                        attribute_journal_line(party_line, party=party, user=actor)
                    payment = Payment.objects.create(
                        document_number=document_number, party=party, payment_date=payment_day,
                        currency=currency, amount=amount, purpose=purpose, journal_entry=entry,
                        description=description, reference=reference,
                    )
                    record_audit_event(user=actor, action=AuditAction.CREATE, entity="Payment",
                                       entity_id=payment.pk, reference=document_number,
                                       previous_state=None, new_state=_snapshot(payment), reason="")
                    record.response_body = {"payment_id": payment.pk, "fingerprint": fingerprint}
                    record.save(update_fields=["response_body"])
                    return payment
        except DuplicateOperationError:
            if IdempotencyRecord.objects.filter(key=idempotency_key).exists():
                return _retry(idempotency_key, fingerprint, actor=actor, obligation=obligation,
                              rate=rate, rate_date=rate_date, allow_unvalued_foreign=allow_unvalued_foreign)
            raise

    document_number = document_number or next_document_number("PMT", year)
    entry = post_journal(
        number=next_document_number("JE", year),
        posting_date=payment_day, description=description or f"Customer payment {document_number}",
        lines=[
            {"account": cash, "debit": amount, "description": "Customer cash receipt", "reference": reference or document_number},
            {"account": obligation, "credit": amount, "description": "Customer payment", "reference": reference or document_number},
        ], source_type="PAYMENT", source_id=document_number,
        currency=currency, rate=rate, rate_date=rate_date, created_by=actor,
    )
    party_line = entry.lines.get(account=obligation)
    attribute_journal_line(party_line, party=party, user=actor)
    payment = Payment.objects.create(
        document_number=document_number, party=party, payment_date=payment_day,
        currency=currency, amount=amount, purpose=purpose, journal_entry=entry,
        description=description, reference=reference,
    )
    record_audit_event(user=actor, action=AuditAction.CREATE, entity="Payment",
                       entity_id=payment.pk, reference=document_number,
                       previous_state=None, new_state=_snapshot(payment), reason="")
    return payment


@transaction.atomic
def reverse_payment(payment, *, reason, user=None):
    """Reverse the posted payment journal; the original Payment remains immutable."""
    actor = _actor(user)
    try:
        payment = Payment.objects.select_for_update().get(pk=getattr(payment, "pk", payment))
    except Payment.DoesNotExist as exc:
        raise PaymentValidationError("Payment does not exist.") from exc
    if hasattr(payment, "cross_currency_settlement"):
        raise PaymentValidationError(
            "A cross-currency settlement payment must be reversed through the settlement aggregate."
        )
    if CustomerAllocation.objects.filter(payment=payment, reversal__isnull=True).exists():
        raise PaymentValidationError("Reverse active allocations before reversing the payment.")
    reversal = reverse_journal(payment.journal_entry, reason, actor)
    attribute_journal_line(reversal.lines.get(account__code=PURPOSE_ACCOUNTS[payment.purpose]),
                           party=payment.party, user=actor)
    return reversal


CROSS_CURRENCY_CLEARING_ACCOUNT = "1910"
CROSS_CURRENCY_OPERATION = "payment.cross_currency_settlement.create"
CROSS_CURRENCY_REVERSAL_OPERATION = "payment.cross_currency_settlement.reverse"


def _rate_8(value):
    try:
        rate_value = quantize_half_up(Decimal(str(value)), 8)
    except (InvalidOperation, TypeError, ValueError, ArithmeticError) as exc:
        raise PaymentValidationError("Settlement rate must be a valid positive number.") from exc
    if not rate_value.is_finite() or rate_value <= 0:
        raise PaymentValidationError("Settlement rate must be greater than zero.")
    return rate_value


def _ccs_amount(value, field):
    try:
        amount = quantize_half_up(Decimal(str(value)), 2)
    except (InvalidOperation, TypeError, ValueError, ArithmeticError) as exc:
        raise PaymentValidationError(f"{field} must be a valid positive number.") from exc
    if not amount.is_finite() or amount <= 0:
        raise PaymentValidationError(f"{field} must be greater than zero.")
    return amount


def _ccs_retry(key, fingerprint, actor):
    record = IdempotencyRecord.objects.get(key=key)
    stored = record.response_body or {}
    if record.operation != CROSS_CURRENCY_OPERATION or stored.get("fingerprint") != fingerprint:
        raise PaymentValidationError("This idempotency key was used for a different settlement.")
    settlement_id = stored.get("settlement_id")
    if not settlement_id:
        raise DuplicateOperationError("Original settlement is still in progress; retry.")
    settlement = CrossCurrencySettlement.objects.select_related(
        "payment", "party", "debt_currency", "payment_currency",
        "cash_journal", "receivable_journal",
    ).get(pk=settlement_id)
    if settlement.cash_journal.created_by_id != getattr(actor, "pk", None):
        raise PaymentValidationError("This settlement belongs to a different user.")
    return settlement


@transaction.atomic
def create_cross_currency_settlement(*, party, payment_date, payment_currency,
                                      payment_amount, debt_currency, debt_amount,
                                      agreed_rate, user=None, document_number=None,
                                      description="", reference="", idempotency_key=None):
    """Record one payment whose currency differs from the customer's debt currency."""
    actor = _actor(user)
    if not isinstance(idempotency_key, str) or not idempotency_key or len(idempotency_key) > 128:
        raise PaymentValidationError("A valid idempotency key is required.")
    party = _resolve_party(party)
    payment_currency = _resolve_currency(payment_currency)
    debt_currency = _resolve_currency(debt_currency)
    if payment_currency.pk == debt_currency.pk:
        raise PaymentValidationError("Cross-currency settlement requires different currencies.")
    payment_amount = _ccs_amount(payment_amount, "payment_amount")
    debt_amount = _ccs_amount(debt_amount, "debt_amount")
    rate = _rate_8(agreed_rate)
    try:
        expected_payment = quantize_half_up(debt_amount * rate, 2)
    except ArithmeticError as exc:
        raise PaymentValidationError("The converted payment exceeds monetary precision.") from exc
    if expected_payment != payment_amount:
        raise PaymentValidationError(
            "payment_amount must equal debt_amount multiplied by agreed_rate, rounded to 2 decimals."
        )
    payment_day = _as_date(payment_date, "payment_date") if not isinstance(payment_date, date_class) else payment_date
    fingerprint = "|".join([
        str(party.pk), str(payment_day), str(payment_currency.pk), str(payment_amount),
        str(debt_currency.pk), str(debt_amount), str(rate), str(document_number or ""),
        str(description).strip(), str(reference).strip(),
    ])
    try:
        with idempotent_operation(key=idempotency_key, operation=CROSS_CURRENCY_OPERATION) as record:
            with transaction.atomic():
                payment = create_payment(
                    party=party, payment_date=payment_day, currency=payment_currency,
                    amount=payment_amount, purpose=PaymentPurpose.RECEIVABLE,
                    description=description, reference=reference, user=actor,
                    document_number=document_number,
                    rate=None, rate_date=None,
                    idempotency_key=bounded_reference(f"{idempotency_key}:payment"),
                    credit_account_code=CROSS_CURRENCY_CLEARING_ACCOUNT,
                    allow_unvalued_foreign=True,
                )
                receivable = Account.objects.get(code=PURPOSE_ACCOUNTS[PaymentPurpose.RECEIVABLE])
                clearing = Account.objects.get(code=CROSS_CURRENCY_CLEARING_ACCOUNT)
                if not receivable.is_active or not receivable.is_posting or not clearing.is_active or not clearing.is_posting:
                    raise PaymentValidationError("Cross-currency settlement accounts are not usable for posting.")
                receivable_journal = post_journal(
                    number=next_document_number("JE", int(gregorian_to_jalali(payment_day).split("/")[0])),
                    posting_date=payment_day,
                    description=f"Cross-currency settlement {payment.document_number}",
                    lines=[
                        {"account": clearing, "debit": debt_amount, "description": "Cross-currency technical clearing", "reference": payment.document_number},
                        {"account": receivable, "credit": debt_amount, "description": "Customer receivable settlement", "reference": payment.document_number},
                    ],
                    source_type="CROSS_CURRENCY_SETTLEMENT",
                    source_id=bounded_reference(idempotency_key, limit=80),
                    currency=debt_currency,
                    rate=None, rate_date=None, created_by=actor,
                    idempotency_key=bounded_reference(f"{idempotency_key}:receivable"),
                    allow_unvalued_foreign=True,
                )
                attribute_journal_line(
                    receivable_journal.lines.get(account=receivable),
                    party=party, user=actor,
                )
                settlement = CrossCurrencySettlement.objects.create(
                    payment=payment, party=party,
                    debt_currency=debt_currency, debt_amount=debt_amount,
                    payment_currency=payment_currency, payment_amount=payment_amount,
                    agreed_rate=rate,
                    rate_direction=f"{payment_currency.code} per {debt_currency.code}",
                    settled_at=timezone.now(),
                    status=CrossCurrencySettlementStatus.POSTED,
                    idempotency_key=idempotency_key,
                    cash_journal=payment.journal_entry,
                    receivable_journal=receivable_journal,
                )
                record.response_body = {"settlement_id": settlement.pk, "fingerprint": fingerprint}
                record.save(update_fields=["response_body"])
                record_audit_event(
                    user=actor, action=AuditAction.CREATE, entity="CrossCurrencySettlement",
                    entity_id=settlement.pk, reference=idempotency_key,
                    previous_state=None,
                    new_state={"payment_id": payment.pk, "debt_currency": debt_currency.code,
                               "debt_amount": str(debt_amount), "payment_currency": payment_currency.code,
                               "payment_amount": str(payment_amount), "agreed_rate": str(rate)},
                    reason="",
                )
                return settlement
    except DuplicateOperationError:
        if IdempotencyRecord.objects.filter(key=idempotency_key).exists():
            return _ccs_retry(idempotency_key, fingerprint, actor)
        raise


@transaction.atomic
def reverse_cross_currency_settlement(settlement, *, reason, user=None, idempotency_key=None):
    """Atomically reverse both settlement journal legs; never one leg alone."""
    actor = _actor(user)
    if not isinstance(reason, str) or not reason.strip():
        raise PaymentValidationError("A reversal reason is required.")
    if not isinstance(idempotency_key, str) or not idempotency_key or len(idempotency_key) > 128:
        raise PaymentValidationError("A valid idempotency key is required.")
    settlement_id = getattr(settlement, "pk", settlement)
    try:
        # Match allocate_payment's lock order before checking either journal.
        payment_id = CrossCurrencySettlement.objects.values_list("payment_id", flat=True).get(pk=settlement_id)
        Payment.objects.select_for_update().get(pk=payment_id)
        settlement = CrossCurrencySettlement.objects.select_for_update(of=("self",)).select_related(
            "payment", "cash_journal", "receivable_journal", "party"
        ).get(pk=settlement_id)
    except CrossCurrencySettlement.DoesNotExist as exc:
        raise PaymentValidationError("Cross-currency settlement does not exist.") from exc
    fingerprint = f"{settlement.pk}|{reason.strip()}"
    if settlement.status == CrossCurrencySettlementStatus.REVERSED:
        record = IdempotencyRecord.objects.filter(
            key=idempotency_key, operation=CROSS_CURRENCY_REVERSAL_OPERATION,
        ).first()
        if record and (record.response_body or {}).get("fingerprint") == fingerprint:
            return settlement
        raise PaymentValidationError("Cross-currency settlement has already been reversed.")
    if CustomerAllocation.objects.filter(payment_id=payment_id, reversal__isnull=True).exists():
        raise PaymentValidationError("Reverse active customer allocations before reversing the settlement.")
    try:
        with idempotent_operation(key=idempotency_key, operation=CROSS_CURRENCY_REVERSAL_OPERATION) as record:
            with transaction.atomic():
                cash_reversal = reverse_journal(settlement.cash_journal, reason.strip(), actor, _allow_cross_currency_settlement=True)
                receivable_reversal = reverse_journal(settlement.receivable_journal, reason.strip(), actor, _allow_cross_currency_settlement=True)
                attribute_journal_line(
                    receivable_reversal.lines.get(account__code=PURPOSE_ACCOUNTS[PaymentPurpose.RECEIVABLE]),
                    party=settlement.party, user=actor,
                )
                CrossCurrencySettlement.objects.filter(pk=settlement.pk).update(status=CrossCurrencySettlementStatus.REVERSED)
                settlement.status = CrossCurrencySettlementStatus.REVERSED
                record.response_body = {"settlement_id": settlement.pk,
                                        "cash_reversal_id": cash_reversal.pk,
                                        "receivable_reversal_id": receivable_reversal.pk,
                                        "fingerprint": fingerprint}
                record.save(update_fields=["response_body"])
                record_audit_event(
                    user=actor, action=AuditAction.REVERSE, entity="CrossCurrencySettlement",
                    entity_id=settlement.pk, reference=settlement.idempotency_key,
                    previous_state={"status": CrossCurrencySettlementStatus.POSTED},
                    new_state={"status": CrossCurrencySettlementStatus.REVERSED,
                               "cash_reversal_id": cash_reversal.pk,
                               "receivable_reversal_id": receivable_reversal.pk},
                    reason=reason.strip(),
                )
                return settlement
    except DuplicateOperationError:
        if IdempotencyRecord.objects.filter(key=idempotency_key).exists():
            raise PaymentValidationError("This key was already used for another reversal.") from None
        raise
