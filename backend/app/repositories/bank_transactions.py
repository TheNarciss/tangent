"""BankTransaction repository — append-only with idempotent upsert.

Bank transactions are immutable once posted: we never UPDATE what they say,
we INSERT new ones with ON CONFLICT DO NOTHING. This preserves the full
history even across multiple syncs. Only the provider's id of a row may
change, when the same transaction comes back under another one.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..aggregator import Transaction
from ..db.models import BankAccount, BankTransaction
from ..finance import fx, merchants

logger = logging.getLogger(__name__)


async def list_transactions(
    session: AsyncSession,
    user_id: uuid.UUID,
    bank_account_id: uuid.UUID,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    limit: int = 50,
) -> list[BankTransaction]:
    """Most recent transactions first, optionally filtered by date range."""
    stmt = (
        select(BankTransaction)
        .where(
            BankTransaction.user_id == user_id,
            BankTransaction.bank_account_id == bank_account_id,
        )
        .order_by(BankTransaction.transaction_date.desc())
        .limit(limit)
    )
    if start_date is not None:
        stmt = stmt.where(BankTransaction.transaction_date >= start_date)
    if end_date is not None:
        stmt = stmt.where(BankTransaction.transaction_date <= end_date)

    res = await session.execute(stmt)
    return list(res.scalars().all())


async def upsert_transactions(
    session: AsyncSession,
    user_id: uuid.UUID,
    bank_account_id: uuid.UUID,
    new_txs: list[Transaction],
) -> int:
    """INSERT ON CONFLICT DO NOTHING on (bank_account_id, provider_transaction_id).

    Returns the number of newly inserted rows. Existing rows are left untouched.
    Append-only by design: bank transactions are immutable once they occur.
    """
    if not new_txs:
        return 0

    await _rekey_known(session, bank_account_id, new_txs)
    rows = [
        {
            "user_id": user_id,
            "bank_account_id": bank_account_id,
            "provider_transaction_id": tx.provider_transaction_id,
            "amount": tx.amount,
            "currency": tx.currency,
            "transaction_date": tx.transaction_date,
            "description": tx.description,
            "category": tx.category,
            "category_source": tx.category_source,
        }
        for tx in new_txs
    ]

    stmt = pg_insert(BankTransaction).values(rows)
    stmt = stmt.on_conflict_do_nothing(
        index_elements=["bank_account_id", "provider_transaction_id"]
    )
    res = await session.execute(stmt)
    await session.commit()

    # SQLAlchemy's typed Result[Any] hides .rowcount, but execute() on a DML
    # statement actually returns CursorResult which exposes it. Justified ignore.
    inserted = res.rowcount or 0  # type: ignore[attr-defined]
    logger.info(
        "Inserted %d new bank_tx for bank_account=%s (skipped %d duplicates)",
        inserted,
        bank_account_id,
        len(rows) - inserted,
    )
    return inserted


def _facts(day: date, amount: float, description: str) -> tuple[date, float, str]:
    return day, round(amount, 2), description.strip()


async def _rekey_known(
    session: AsyncSession, bank_account_id: uuid.UUID, new_txs: list[Transaction]
) -> int:
    """Give its new id to a transaction already recorded under another one.

    Powens numbers transactions per connection: once a bank is connected
    again, the account's history comes back under new ids. A row of the same
    account, same day, same amount, same label, that this batch does not
    name, is that transaction; it keeps its category and takes the new id,
    one row for one transaction, so two identical coffees stay two.
    """
    names = {tx.provider_transaction_id for tx in new_txs}
    known = set(
        (
            await session.execute(
                select(BankTransaction.provider_transaction_id).where(
                    BankTransaction.bank_account_id == bank_account_id,
                    BankTransaction.provider_transaction_id.in_(names),
                )
            )
        ).scalars()
    )
    rows = (
        await session.execute(
            select(
                BankTransaction.id,
                BankTransaction.provider_transaction_id,
                BankTransaction.transaction_date,
                BankTransaction.amount,
                BankTransaction.description,
            ).where(
                BankTransaction.bank_account_id == bank_account_id,
                BankTransaction.transaction_date.in_({tx.transaction_date for tx in new_txs}),
            )
        )
    ).all()
    unnamed: dict[tuple[date, float, str], list[uuid.UUID]] = {}
    for row in rows:
        if row.provider_transaction_id not in names:
            key = _facts(row.transaction_date, row.amount, row.description)
            unnamed.setdefault(key, []).append(row.id)
    moved = 0
    for tx in new_txs:
        if tx.provider_transaction_id in known:
            continue
        same = unnamed.get(_facts(tx.transaction_date, tx.amount, tx.description))
        if same:
            await session.execute(
                update(BankTransaction)
                .where(BankTransaction.id == same.pop())
                .values(provider_transaction_id=tx.provider_transaction_id)
            )
            known.add(tx.provider_transaction_id)
            moved += 1
    if moved:
        logger.info(
            "Recognised %d bank_tx under new ids for bank_account=%s", moved, bank_account_id
        )
    return moved


LEARNED_SOURCE = "history"  # category_source when a past decision on the same merchant decided


async def learned_categories(session: AsyncSession, user_id: uuid.UUID) -> dict[str, str]:
    """Merchant → category, from what was decided before for this user.

    A merchant is a folded label (`merchants.fold`). The user's own choice
    wins; otherwise the most recent decision, whoever made it.
    """
    stmt = (
        select(
            BankTransaction.description,
            BankTransaction.category,
            BankTransaction.category_source,
            BankTransaction.category_resolved_at,
            BankTransaction.transaction_date,
        )
        .where(BankTransaction.user_id == user_id, BankTransaction.category.is_not(None))
        .order_by(BankTransaction.transaction_date.desc())
    )
    rows = (await session.execute(stmt)).all()
    return learn(
        [
            (str(d), str(c), s, r or datetime.combine(t, datetime.min.time(), UTC))
            for d, c, s, r, t in rows
        ]
    )


def learn(rows: list[tuple[str, str, str | None, datetime]]) -> dict[str, str]:
    """(label, category, source, when) → merchant → category. Pure, testable."""
    best: dict[str, tuple[int, datetime, str]] = {}
    for label, category, source, when in rows:
        key = merchants.fold(label)
        rank = (1 if source == "user" else 0, when, category)
        if key not in best or rank[:2] > best[key][:2]:
            best[key] = rank
    return {key: category for key, (_, _, category) in best.items()}


async def apply_learned_categories(session: AsyncSession, user_id: uuid.UUID) -> int:
    """Fill the empty categories a past decision on the same merchant can decide."""
    learned = await learned_categories(session, user_id)
    if not learned:
        return 0
    stmt = select(BankTransaction.id, BankTransaction.description).where(
        BankTransaction.user_id == user_id,
        BankTransaction.category.is_(None),
        BankTransaction.category_source.is_distinct_from("user"),
    )
    by_category: dict[str, list[uuid.UUID]] = {}
    for row_id, description in (await session.execute(stmt)).all():
        category = learned.get(merchants.fold(str(description)))
        if category:
            by_category.setdefault(category, []).append(row_id)
    now = datetime.now(UTC)
    for category, ids in by_category.items():
        await session.execute(
            update(BankTransaction)
            .where(BankTransaction.id.in_(ids))
            .values(category=category, category_source=LEARNED_SOURCE, category_resolved_at=now)
        )
    await session.commit()
    return sum(len(ids) for ids in by_category.values())


async def update_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    transaction_id: uuid.UUID,
    category: str,
    source: Literal["api", "llm", "user"] = "user",
) -> BankTransaction | None:
    """Update the category of a bank transaction, tagging the source. ADR-021.

    Filtered by user_id (multi-tenant). Returns the updated row or None if
    not found / not owned. Does NOT commit — caller must commit.
    """
    now = datetime.now(UTC)
    stmt = (
        update(BankTransaction)
        .where(
            BankTransaction.id == transaction_id,
            BankTransaction.user_id == user_id,
        )
        .values(
            category=category,
            category_source=source,
            category_resolved_at=now,
        )
        .returning(BankTransaction)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def list_recent_all_accounts(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    limit: int = 20,
) -> list[tuple[BankTransaction, BankAccount]]:
    """Latest N transactions across ALL bank accounts of the user.

    Joined with BankAccount so the response can include the account name
    (used by the Dashboard 'Mouvements récents' tile for context).
    Ordered by transaction_date desc, with id as tiebreaker for stability.
    """
    stmt = (
        select(BankTransaction, BankAccount)
        .join(BankAccount, BankTransaction.bank_account_id == BankAccount.id)
        .where(BankTransaction.user_id == user_id)
        .order_by(
            BankTransaction.transaction_date.desc(),
            BankTransaction.id.desc(),
        )
        .limit(limit)
    )
    res = await session.execute(stmt)
    return [(tx, acc) for tx, acc in res.all()]


async def search(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    text: str | None = None,
    category: str | None = None,
    bank_account_id: uuid.UUID | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    limit: int = 50,
) -> list[tuple[BankTransaction, BankAccount]]:
    """Transactions matching every filter given, across the user's accounts, newest first."""
    stmt = (
        select(BankTransaction, BankAccount)
        .join(BankAccount, BankTransaction.bank_account_id == BankAccount.id)
        .where(BankTransaction.user_id == user_id)
        .order_by(BankTransaction.transaction_date.desc(), BankTransaction.id.desc())
        .limit(limit)
    )
    if text:
        stmt = stmt.where(BankTransaction.description.icontains(text, autoescape=True))
    if category:
        stmt = stmt.where(BankTransaction.category == category)
    if bank_account_id is not None:
        stmt = stmt.where(BankTransaction.bank_account_id == bank_account_id)
    if start_date is not None:
        stmt = stmt.where(BankTransaction.transaction_date >= start_date)
    if end_date is not None:
        stmt = stmt.where(BankTransaction.transaction_date <= end_date)
    return [(tx, acc) for tx, acc in (await session.execute(stmt)).all()]


# Accounts whose debits are day-to-day spending (transfers out of savings or
# investment wrappers are not expenses).
_SPENDING_ACCOUNT_TYPES = ("checking", "card", "joint")


async def _eur_sum(rows: list[Any]) -> float | None:
    """(currency, total) rows added up in euros (ADR-038); None when none converts."""
    factors = await fx.to_eur_factors(ccy for ccy, _ in rows)
    known = [float(total) * factors[fx.code(ccy)] for ccy, total in rows if fx.code(ccy) in factors]
    return sum(known) if known else None


async def monthly_outflow(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    days: int = 90,
) -> float | None:
    """Average monthly debits on the user's current accounts over `days` days.

    Feeds the précaution step of the « prochain euro » verdict. Transfers to
    a livret or a PEA count as debits here, which overstates spending a
    little and therefore the précaution target: prudent by construction.
    Returns None when no debit was synced in the window.
    """
    since = date.today() - timedelta(days=days)
    stmt = (
        select(BankAccount.currency, func.sum(BankTransaction.amount))
        .join(BankAccount, BankTransaction.bank_account_id == BankAccount.id)
        .where(
            BankTransaction.user_id == user_id,
            BankTransaction.transaction_date >= since,
            BankTransaction.amount < 0,
            BankAccount.type.in_(_SPENDING_ACCOUNT_TYPES),
        )
        .group_by(BankAccount.currency)
    )
    total = await _eur_sum(list((await session.execute(stmt)).all()))
    if total is None:
        return None
    return -total / (days / 30.4375)


# Accounts a transfer *into* is saving: regulated envelopes and investment wrappers.
_SAVING_ACCOUNT_TYPES = (
    "livret_a",
    "livret_b",
    "ldds",
    "lep",
    "pel",
    "cel",
    "csl",
    "cat",
    "pea",
    "cto",
    "life_insurance",
    "per",
    "capitalisation",
)


async def monthly_inflow_to_savings(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    days: int = 90,
) -> float | None:
    """Average monthly credits on savings and investment accounts over `days` days.

    Feeds the « taux d'épargne » verdict as the observed saving, next to the
    monthly contribution the profile declares. Interest credited by the bank
    counts too, which overstates it slightly. None when nothing was synced.
    """
    since = date.today() - timedelta(days=days)
    stmt = (
        select(BankAccount.currency, func.sum(BankTransaction.amount))
        .join(BankAccount, BankTransaction.bank_account_id == BankAccount.id)
        .where(
            BankTransaction.user_id == user_id,
            BankTransaction.transaction_date >= since,
            BankTransaction.amount > 0,
            BankAccount.type.in_(_SAVING_ACCOUNT_TYPES),
        )
        .group_by(BankAccount.currency)
    )
    total = await _eur_sum(list((await session.execute(stmt)).all()))
    if total is None:
        return None
    return total / (days / 30.4375)


# Money that leaves a current account without being spent: moved to a livret or
# a PEA, or paying back a loan. Tracking spending means leaving those out.
_NOT_SPENDING_CATEGORIES = ("epargne_investissement", "remboursement")

# A transfer is « internal » only when the other side exists: the same amount,
# landing on another of the user's own accounts within a few days. The
# categoriser labels every outgoing transfer « virement_interne » — including
# the money sent to a card account Tangent does not know, which from here is
# simply money gone. Matching the two legs is what decides, not the label.
_TRANSFER_WINDOW_DAYS = 3


def _has_counterpart(tx: type[BankTransaction]) -> Any:
    """EXISTS: a transaction of the opposite sign on another own account, days apart."""
    other = aliased(BankTransaction)
    return (
        select(other.id)
        .where(
            other.user_id == tx.user_id,
            other.bank_account_id != tx.bank_account_id,
            other.amount == -tx.amount,
            other.transaction_date >= tx.transaction_date - timedelta(days=_TRANSFER_WINDOW_DAYS),
            other.transaction_date <= tx.transaction_date + timedelta(days=_TRANSFER_WINDOW_DAYS),
        )
        .exists()
    )


async def spending_by_month_and_category(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    since: date,
) -> list[tuple[date, str | None, float]]:
    """Debits on current accounts since `since`, summed per month and category.

    One grouped query: (month start, category, total spent as a positive
    figure). Uncategorised transactions come back with a None category, so the
    screen can say how much of the picture is still unlabelled.
    """
    month = func.date_trunc("month", BankTransaction.transaction_date).label("month")
    stmt = (
        select(
            month, BankTransaction.category, BankAccount.currency, func.sum(BankTransaction.amount)
        )
        .join(BankAccount, BankTransaction.bank_account_id == BankAccount.id)
        .where(
            BankTransaction.user_id == user_id,
            BankTransaction.transaction_date >= since,
            BankTransaction.amount < 0,
            BankAccount.type.in_(_SPENDING_ACCOUNT_TYPES),
            (BankTransaction.category.is_(None))
            | (BankTransaction.category.not_in(_NOT_SPENDING_CATEGORIES)),
            ~_has_counterpart(BankTransaction),
        )
        .group_by(month, BankTransaction.category, BankAccount.currency)
        .order_by(month)
    )
    rows = (await session.execute(stmt)).all()
    factors = await fx.to_eur_factors(ccy for _, _, ccy, _ in rows)
    spent: dict[tuple[date, str | None], float] = {}
    for m, category, ccy, total in rows:
        factor = factors.get(fx.code(ccy))
        if factor is None:
            continue
        key = (m.date() if isinstance(m, datetime) else m, category)
        spent[key] = spent.get(key, 0.0) - float(total) * factor
    return [(first_day, category, total) for (first_day, category), total in spent.items()]


async def income_by_month(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    since: date,
) -> list[tuple[date, float]]:
    """Credits on current accounts since `since`, summed per month.

    Money moved in from one's own accounts is not income and is left out —
    recognised by its other leg, not by a label; everything else that lands on
    a current account counts: salary, refunds, a friend paying back dinner.
    """
    month = func.date_trunc("month", BankTransaction.transaction_date).label("month")
    stmt = (
        select(month, BankAccount.currency, func.sum(BankTransaction.amount))
        .join(BankAccount, BankTransaction.bank_account_id == BankAccount.id)
        .where(
            BankTransaction.user_id == user_id,
            BankTransaction.transaction_date >= since,
            BankTransaction.amount > 0,
            BankAccount.type.in_(_SPENDING_ACCOUNT_TYPES),
            ~_has_counterpart(BankTransaction),
        )
        .group_by(month, BankAccount.currency)
        .order_by(month)
    )
    rows = (await session.execute(stmt)).all()
    factors = await fx.to_eur_factors(ccy for _, ccy, _ in rows)
    earned: dict[date, float] = {}
    for m, ccy, total in rows:
        factor = factors.get(fx.code(ccy))
        if factor is None:
            continue
        first_day = m.date() if isinstance(m, datetime) else m
        earned[first_day] = earned.get(first_day, 0.0) + float(total) * factor
    return list(earned.items())


async def spending_by_description(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    since: date,
) -> list[tuple[str, float, int]]:
    """Debits on current accounts since `since`, summed per bank description.

    Raw labels, as the bank wrote them: the caller folds « CB CARREFOUR 12/09 »
    and « CB CARREFOUR 03/09 » together.
    """
    stmt = (
        select(
            BankTransaction.description,
            BankAccount.currency,
            func.sum(BankTransaction.amount),
            func.count(BankTransaction.id),
        )
        .join(BankAccount, BankTransaction.bank_account_id == BankAccount.id)
        .where(
            BankTransaction.user_id == user_id,
            BankTransaction.transaction_date >= since,
            BankTransaction.amount < 0,
            BankAccount.type.in_(_SPENDING_ACCOUNT_TYPES),
            (BankTransaction.category.is_(None))
            | (BankTransaction.category.not_in(_NOT_SPENDING_CATEGORIES)),
            ~_has_counterpart(BankTransaction),
        )
        .group_by(BankTransaction.description, BankAccount.currency)
    )
    rows = (await session.execute(stmt)).all()
    factors = await fx.to_eur_factors(ccy for _, ccy, _, _ in rows)
    spent: dict[str, tuple[float, int]] = {}
    for d, ccy, total, n in rows:
        factor = factors.get(fx.code(ccy))
        if factor is None:
            continue
        before, count = spent.get(str(d), (0.0, 0))
        spent[str(d)] = (before - float(total) * factor, count + int(n))
    return [(d, total, n) for d, (total, n) in spent.items()]
