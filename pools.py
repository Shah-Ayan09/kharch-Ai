"""Exact amounts and pool accounting. Callers supply a PostgreSQL cursor."""
from decimal import Decimal, InvalidOperation

CATEGORIES = {
    'personal': ['Food', 'Entertainment', 'Shopping', 'Groceries', 'Mart',
                 'Bills / Subscriptions', 'Others'],
    'household': ['Fuel', 'Electricity', 'Rent / Maintenance', 'School Fees',
                  'Salaries', 'Transfer', 'Others'],
}
BUCKETS = tuple(CATEGORIES)


def expense_details(bucket, data):
    category = data.get('category')
    if category not in CATEGORIES.get(bucket, ()):
        raise ValueError('Choose a category for this pool.')
    if category != 'Others':
        return category, None
    description = data.get('description')
    if not isinstance(description, str) or not description.strip():
        raise ValueError('Describe the expense.')
    return category, description.strip()


def money(value, allow_zero=False):
    try:
        n = Decimal(str(value))
        if (n.is_finite() and 0 <= n < 10**16 and (allow_zero or n > 0)
                and n.as_tuple().exponent >= -2 and n == n.quantize(Decimal('0.01'))):
            return n
    except InvalidOperation:
        pass
    raise ValueError('Enter a valid amount with at most two decimal places.')


def suggest_credit(amount):
    if amount <= 20000:
        return 'personal'
    if amount >= 100000:
        return 'household'
    return None


def lock_pools(cur):
    # Serialize the snapshot boundary, absolute corrections and balance changes.
    cur.execute('SELECT pg_advisory_xact_lock(478231)')


def save_transaction(cur, date, time, amount, direction, bucket, category, description=None):
    lock_pools(cur)
    cur.execute("""
        INSERT INTO transactions
            (date, time, amount, exact_amount, direction, bucket, category, description, after_snapshot)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,
                EXISTS (SELECT 1 FROM pool_events WHERE kind='snapshot'))
        RETURNING id
    """, (date, time, amount, amount, direction, bucket, category, description))
    return cur.fetchone()[0]


def available(cur):
    cur.execute("""
        WITH flows AS (
            SELECT bucket, CASE WHEN direction='credit' THEN exact_amount
                                ELSE -exact_amount END AS delta
            FROM transactions WHERE after_snapshot AND bucket IS NOT NULL
        )
        SELECT SUM(personal) + COALESCE((SELECT SUM(delta) FROM flows WHERE bucket='personal'),0),
               SUM(household) + COALESCE((SELECT SUM(delta) FROM flows WHERE bucket='household'),0)
        FROM pool_events
    """)
    personal, household = cur.fetchone()
    if personal is None:
        return None
    return {'personal': personal, 'household': household}


def record_event(cur, data):
    lock_pools(cur)
    balances = available(cur)
    kind = data.get('kind')
    reversal = None
    if kind == 'snapshot':
        if balances:
            raise ValueError('Starting amounts already saved.')
        household = money(data.get('household'), True)
        personal = money(data.get('bank'), True) - household
        if personal < 0:
            raise ValueError('Household cannot exceed the bank amount.')
    elif not balances:
        raise ValueError('Set starting amounts first.')
    elif kind == 'correction':
        bucket = data.get('bucket')
        if bucket not in BUCKETS:
            raise ValueError('Choose a pool.')
        delta = money(data.get('amount'), True) - balances[bucket]
        personal, household = (delta, 0) if bucket == 'personal' else (0, delta)
    elif kind == 'move':
        source = data.get('source', 'household')
        if source not in BUCKETS:
            raise ValueError('Choose a source pool.')
        amount = money(data.get('amount'))
        personal = amount if source == 'household' else -amount
        household = -personal
    elif kind == 'reversal':
        reversal = data.get('id')
        if type(reversal) is not int:
            raise ValueError('Choose a move.')
        cur.execute("""
            SELECT -personal, -household FROM pool_events m
            WHERE kind='move' AND id=%s
              AND NOT EXISTS (SELECT 1 FROM pool_events WHERE reverses=m.id)
        """, (reversal,))
        row = cur.fetchone()
        if not row:
            raise ValueError('Move missing or already reversed.')
        personal, household = row
    else:
        raise ValueError('Unknown action.')
    if kind in ('move', 'reversal'):
        source = 'personal' if personal < 0 else 'household'
        if abs(personal) > balances[source]:
            raise ValueError(f'Not enough available in {source.title()}.')
    cur.execute("""
        INSERT INTO pool_events(kind,personal,household,reverses)
        VALUES (%s,%s,%s,%s)
    """, (kind, personal, household, reversal))


def history(cur):
    cur.execute("""
        SELECT e.id, e.kind, e.personal, e.household, e.recorded_at, e.reverses,
               EXISTS (SELECT 1 FROM pool_events WHERE reverses=e.id) AS reversed
        FROM pool_events e ORDER BY e.id DESC
    """)
    return [dict(zip(('id','kind','personal','household','date','reverses','reversed'), row))
            for row in cur.fetchall()]
