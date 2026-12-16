from datetime import date
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model

from accounting.coa import seed_chart_of_accounts
from accounting.models import Account, JournalStatus
from accounting.services import JournalValidationError, reverse_journal
from currencies.models import Currency
from parties.models import Party

from .models import CrossCurrencySettlement, CrossCurrencySettlementStatus, PaymentPurpose
from .services import (
    PaymentValidationError,
    create_cross_currency_settlement,
    reverse_cross_currency_settlement,
)


@pytest.fixture
def ccs_setup(db):
    user = get_user_model().objects.create_user(username="ccs-user")
    afn = Currency.objects.create(code="AFN", name="Afghani", is_base=True)
    usd = Currency.objects.create(code="USD", name="US Dollar", is_base=False)
    seed_chart_of_accounts()
    customer = Party.objects.create(name="Ahmad", is_customer=True)
    return user, afn, usd, customer


def test_cross_currency_settlement_keeps_cash_and_debt_currencies_separate(ccs_setup):
    user, afn, usd, customer = ccs_setup
    settlement = create_cross_currency_settlement(
        party=customer, payment_date=date(2026, 9, 28),
        payment_currency=afn, payment_amount=Decimal("216000.00"),
        debt_currency=usd, debt_amount=Decimal("3000.00"),
        agreed_rate=Decimal("72"),
        user=user, document_number="PMT-CCS-1",
        idempotency_key="ccs-1",
    )
    assert settlement.payment.currency_id == afn.id
    assert settlement.debt_currency_id == usd.id
    assert settlement.payment_amount == Decimal("216000.00")
    assert settlement.debt_amount == Decimal("3000.00")
    assert settlement.agreed_rate == Decimal("72.00000000")
    assert settlement.cash_journal.currency_id == afn.id
    assert settlement.receivable_journal.currency_id == usd.id
    assert settlement.cash_journal.lines.get(account__code="1110").debit == Decimal("216000.00")
    assert settlement.cash_journal.lines.get(account__code="1910").credit == Decimal("216000.00")
    assert settlement.receivable_journal.lines.get(account__code="1910").debit == Decimal("3000.00")
    assert settlement.receivable_journal.lines.get(account__code="1310").credit == Decimal("3000.00")
    assert settlement.receivable_journal.lines.get(account__code="1310").party_ledger_attribution.party_id == customer.id
    assert settlement.cash_journal.afn_total is not None
    assert settlement.receivable_journal.afn_total is None


def test_cross_currency_settlement_is_idempotent(ccs_setup):
    user, afn, usd, customer = ccs_setup
    kwargs = dict(
        party=customer, payment_date=date(2026, 9, 28),
        payment_currency=afn, payment_amount=Decimal("216000.00"),
        debt_currency=usd, debt_amount=Decimal("3000.00"),
        agreed_rate=Decimal("72"), user=user,
        document_number="PMT-CCS-2", idempotency_key="ccs-2",
    )
    first = create_cross_currency_settlement(**kwargs)
    second = create_cross_currency_settlement(**kwargs)
    assert first.pk == second.pk
    assert CrossCurrencySettlement.objects.count() == 1
    with pytest.raises(PaymentValidationError):
        create_cross_currency_settlement(**{**kwargs, "user": None})


def test_cross_currency_settlement_rejects_rate_mismatch(ccs_setup):
    user, afn, usd, customer = ccs_setup
    with pytest.raises(PaymentValidationError, match="payment_amount"):
        create_cross_currency_settlement(
            party=customer, payment_date=date(2026, 9, 28),
            payment_currency=afn, payment_amount=Decimal("215000.00"),
            debt_currency=usd, debt_amount=Decimal("3000.00"),
            agreed_rate=Decimal("72"), user=user,
            document_number="PMT-CCS-3", idempotency_key="ccs-3",
        )


def test_cross_currency_settlement_reversal_is_atomic_and_blocks_independent_leg_reversal(ccs_setup):
    user, afn, usd, customer = ccs_setup
    settlement = create_cross_currency_settlement(
        party=customer, payment_date=date(2026, 9, 28),
        payment_currency=afn, payment_amount=Decimal("216000.00"),
        debt_currency=usd, debt_amount=Decimal("3000.00"),
        agreed_rate=Decimal("72"), user=user,
        document_number="PMT-CCS-4", idempotency_key="ccs-4",
    )
    with pytest.raises(JournalValidationError, match="settlement aggregate"):
        reverse_journal(settlement.receivable_journal, "wrong path", user)
    reversed_settlement = reverse_cross_currency_settlement(
        settlement, reason="Correction", user=user, idempotency_key="ccs-rev-4"
    )
    assert reversed_settlement.status == CrossCurrencySettlementStatus.REVERSED
    settlement.cash_journal.refresh_from_db()
    settlement.receivable_journal.refresh_from_db()
    assert settlement.cash_journal.status == JournalStatus.REVERSED
    assert settlement.receivable_journal.status == JournalStatus.REVERSED


def test_cross_currency_settlement_rejects_same_currency(ccs_setup):
    user, afn, usd, customer = ccs_setup
    with pytest.raises(PaymentValidationError, match="different currencies"):
        create_cross_currency_settlement(
            party=customer, payment_date=date(2026, 9, 28),
            payment_currency=afn, payment_amount=Decimal("3000.00"),
            debt_currency=afn, debt_amount=Decimal("3000.00"),
            agreed_rate=Decimal("1"), user=user,
            document_number="PMT-CCS-5", idempotency_key="ccs-5",
        )


def test_half_cent_settlement_and_replay_use_the_posted_debt_currency(ccs_setup):
    from party_ledger.ledger import party_balance
    from .models import Payment
    from accounting.models import JournalEntry

    user, afn, usd, customer = ccs_setup
    args = dict(party=customer, payment_date=date(2026, 9, 28), payment_currency=afn,
                payment_amount="70.01", debt_currency=usd, debt_amount="1",
                agreed_rate="70.005", user=user, idempotency_key="ccs-tie")
    settlement = create_cross_currency_settlement(**args)
    assert settlement.payment_amount == Decimal("70.01")
    assert party_balance(customer, currency=usd, balance_type="RECEIVABLE")["balance"] == -1
    reversal = dict(reason="Mistaken currency", user=user, idempotency_key="undo-ccs")
    reverse_cross_currency_settlement(settlement, **reversal)
    assert party_balance(customer, currency=usd, balance_type="RECEIVABLE")["balance"] == 0
    assert reverse_cross_currency_settlement(settlement, **reversal).pk == settlement.pk
    with pytest.raises(PaymentValidationError):
        reverse_cross_currency_settlement(settlement, **{**reversal, "reason": "Different"})
    assert Payment.objects.count() == 1
    assert JournalEntry.objects.count() == 4


@pytest.mark.parametrize("field", ["agreed_rate", "payment_amount", "debt_amount"])
def test_nonfinite_settlement_has_no_effect(ccs_setup, field):
    user, afn, usd, customer = ccs_setup
    args = dict(party=customer, payment_date=date(2026, 9, 28), payment_currency=afn,
                payment_amount="70.00", debt_currency=usd, debt_amount="1",
                agreed_rate="70", user=user, idempotency_key="invalid")
    args[field] = "NaN"
    with pytest.raises(PaymentValidationError):
        create_cross_currency_settlement(**args)
    assert not CrossCurrencySettlement.objects.exists()


def test_full_length_key_is_safe_for_both_journals_and_retry(ccs_setup):
    user, afn, usd, customer = ccs_setup
    args = dict(party=customer, payment_date=date(2026, 9, 28), payment_currency=afn,
                payment_amount="70.00", debt_currency=usd, debt_amount=1,
                agreed_rate="70", user=user, idempotency_key="k" * 128)
    posted = create_cross_currency_settlement(**args)
    assert posted.idempotency_key == args["idempotency_key"]
    assert len(posted.receivable_journal.source_id) <= 80
    assert create_cross_currency_settlement(**args).pk == posted.pk
    assert CrossCurrencySettlement.objects.count() == 1
