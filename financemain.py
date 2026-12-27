from contextlib import closing
import pools
import sqlite3
import re
from flask import Flask, request, jsonify
import json
import os
from calendar import monthrange
from decimal import Decimal
from datetime import date, datetime, timedelta, timezone
import psycopg2
from psycopg2.extras import RealDictCursor
from pywebpush import webpush, WebPushException

# --- VAPID CONFIGURATION ---
VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY')
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY')
VAPID_EMAIL = os.environ.get('VAPID_EMAIL', 'mailto:test@example.com')

# --- DATABASE CONNECTION ---
DATABASE_URL = os.environ.get('DATABASE_URL')

def get_db_connection():
    """Connect to PostgreSQL database."""
    return psycopg2.connect(DATABASE_URL)

def initialize_database():
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute('''
    CREATE TABLE IF NOT EXISTS transactions (
        id SERIAL PRIMARY KEY,
        date TEXT NOT NULL,
        time TEXT NOT NULL,
        amount REAL NOT NULL,
        category TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        direction TEXT NOT NULL DEFAULT 'debit' CHECK (direction IN ('debit', 'credit')),
        bucket TEXT CHECK (bucket IN ('personal', 'household')),
        exact_amount NUMERIC(18,2) CHECK (exact_amount > 0),
        after_snapshot BOOLEAN NOT NULL DEFAULT FALSE,
        description TEXT
    )
    ''')
    cur.execute('''
    CREATE TABLE IF NOT EXISTS deleted_transactions (
        id SERIAL PRIMARY KEY,
        original_id INTEGER,
        date TEXT NOT NULL,
        time TEXT NOT NULL,
        amount REAL NOT NULL,
        category TEXT,
        deleted_at TIMESTAMP DEFAULT NOW(),
        direction TEXT NOT NULL DEFAULT 'debit' CHECK (direction IN ('debit', 'credit')),
        bucket TEXT CHECK (bucket IN ('personal', 'household')),
        exact_amount NUMERIC(18,2) CHECK (exact_amount > 0),
        after_snapshot BOOLEAN NOT NULL DEFAULT FALSE,
        description TEXT,
        original_created_at TIMESTAMP
    )
    ''')
    cur.execute("""
    CREATE TABLE IF NOT EXISTS pool_events (
        id BIGSERIAL PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('snapshot','correction','move','reversal')),
        personal NUMERIC(18,2) NOT NULL,
        household NUMERIC(18,2) NOT NULL,
        reverses BIGINT UNIQUE REFERENCES pool_events(id),
        recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
    );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id SERIAL PRIMARY KEY, subscription TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    cur.close()
    conn.close()
    print("✅ Database ready (PostgreSQL)")

# --- SMS PARSER ---
def parse_sms(text):
    if "OTP" in text.upper() or "Valid for" in text:
        print("⏭️ Ignored: OTP message")
        return None
    incoming = re.search(r"\b(received from|credited)\b", text, re.I)
    outgoing = re.search(r"\b(debited|sent to)\b", text, re.I)
    if bool(incoming) == bool(outgoing) or re.search(r"\b(failed|declined|not credited)\b", text, re.I):
        return None
    direction = 'credit' if incoming else 'debit'
    match = re.search(r"\b(?:PKR|Rs\.?)\s*(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?(?!\d|[.,]\d)", text, re.I)
    if not match:
        return None
    try:
        amount = pools.money(match[1].replace(',', '') + (match[2] or ''))
    except ValueError:
        return None

    date_match = re.search(r"on\s+(\d{2}-[A-Za-z]{3}-\d{4})", text, re.IGNORECASE)
    if not date_match:
        print("❌ Could not find date in SMS")
        return None
    date = date_match.group(1)
    
    time_match = re.search(r"at\s+(\d{2}:\d{2})", text, re.IGNORECASE)
    if not time_match:
        print("❌ Could not find time in SMS")
        return None
    time = time_match.group(1)
    
    if "sent to" in text.lower():
        recipient_match = re.search(r"sent to\s+([A-Za-z\.\s\(\)]+?)(?:\s+\(|\s+as\s+|$)", text, re.IGNORECASE)
        merchant = recipient_match.group(1).strip() if recipient_match else "Unknown Recipient"
    else:
        merchant = "Unknown Merchant"
    
    return {
        "amount": amount,
        "direction": direction,
        "bucket": pools.suggest_credit(amount) if incoming else None,
        "date": convert_date_to_iso(date),
        "time": time,
        "merchant": merchant
    }

def convert_date_to_iso(date_str):
    try:
        dt = datetime.strptime(date_str, "%d-%b-%Y")
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return date_str

app = Flask(__name__)

@app.route("/api/pending")
def api_pending():
    """Return pool decisions and unclassified expenses."""
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""
        SELECT id, date, time, COALESCE(exact_amount,amount::text::numeric) AS amount, direction, bucket, category, description
        FROM transactions
        WHERE bucket IS NULL OR (direction='debit' AND category IS NULL)
        ORDER BY id DESC
    """)
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return jsonify([dict(r) for r in rows])

# --- PWA ROUTES ---
@app.route("/manifest.json")
def manifest():
    with open('manifest.json', 'r', encoding='utf-8') as f:
        return f.read(), 200, {'Content-Type': 'application/manifest+json'}

@app.route("/service-worker.js")
def service_worker():
    with open('service-worker.js', 'r', encoding='utf-8') as f:
        return f.read(), 200, {'Content-Type': 'application/javascript'}

# --- PUSH NOTIFICATION SUBSCRIPTION ---
@app.route("/subscribe", methods=["POST"])
def subscribe():
    """Save the user's push subscription."""
    data = request.get_json()
    subscription = json.dumps(data)
    
    conn = get_db_connection()
    cur = conn.cursor()
    # Clear old subscriptions (only one user)
    cur.execute('DELETE FROM push_subscriptions')
    cur.execute('INSERT INTO push_subscriptions (subscription) VALUES (%s)', (subscription,))
    conn.commit()
    cur.close()
    conn.close()
    
    print("✅ Push subscription saved")
    return jsonify({"success": True}), 200

@app.route("/vapid-public-key")
def vapid_public_key():
    """Return the VAPID public key for the frontend."""
    return jsonify({"publicKey": VAPID_PUBLIC_KEY})

# --- SEND PUSH NOTIFICATION ---
def send_push_notification(amount, date, time, transaction_id, direction):
    """Send a push notification to all subscribed devices."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute('SELECT subscription FROM push_subscriptions')
    rows = cur.fetchall()
    cur.close()
    conn.close()
    
    if not rows:
        print("⚠️ No push subscriptions found")
        return
    
    payload = json.dumps({
        "title": f"New {direction}",
        "body": f"Rs {amount:.2f} on {date} at {time}\nTap to review",
        "url": f"/categorize?id={transaction_id}"
    })
    
    for row in rows:
        try:
            subscription_info = json.loads(row[0])
            webpush(
                subscription_info=subscription_info,
                data=payload,
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims={"sub": VAPID_EMAIL}
            )
            print(f"📨 Push notification sent!")
        except WebPushException as e:
            print(f"❌ Push failed: {e}")

# --- CLEAR DATA ---
@app.route("/clear")
def clear_data():
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute('DELETE FROM transactions')
    conn.commit()
    cur.close()
    conn.close()
    return "✅ All transactions deleted!"

def period_bounds(days):
    # SMS dates are local Pakistan calendar dates. Include today exactly once.
    today = datetime.now(timezone(timedelta(hours=5))).date()
    if days <= 0:
        return '', '9999-12-31'
    return (today - timedelta(days=min(days, 365000)-1)).isoformat(), today.isoformat()


def spending_pattern(days, start, end, amounts):
    """Return contiguous calendar buckets, including intervals with no debits."""
    if days <= 0:
        if not amounts:
            return []
        first = date.fromisoformat(min(amounts) + '-01')
        last = date.fromisoformat(period_bounds(1)[1])
        if max(amounts) > last.isoformat()[:7]:
            last = date.fromisoformat(max(amounts) + '-01')
            last = last.replace(day=monthrange(last.year, last.month)[1])
    else:
        first, last = date.fromisoformat(start), date.fromisoformat(end)

    bins = []
    while first <= last:
        if days <= 0:
            stop = min(last, first.replace(day=monthrange(first.year, first.month)[1]))
            amount = amounts.get(first.isoformat()[:7], Decimal(0))
        else:
            length = 1 if days <= 14 else 7
            stop = min(last, first + timedelta(days=length - 1))
            amount = sum(amounts.get((first + timedelta(days=i)).isoformat(), 0)
                         for i in range((stop - first).days + 1))
        bins.append(dict(start=first.isoformat(), end=stop.isoformat(), amount=format(Decimal(amount), 'f')))
        if stop == last:
            break
        first = stop + timedelta(days=1)
    return bins


# --- API SPENDING ---
@app.route("/api/spending")
def api_spending():
    days = request.args.get('days', default=30, type=int)
    start, end = period_bounds(days)
    bucket = request.args.get('bucket', 'personal')
    previous = (date.fromisoformat(start) - timedelta(days=min(days, 365000))).isoformat() if start else ''

    # Use one snapshot for the category chart, timeline and adjacent comparison.
    # Only a single subtotal is needed for the previous period.
    with closing(get_db_connection()) as conn, conn.cursor() as cur:
        cur.execute("""
            WITH grouped AS (
            SELECT CASE WHEN date < %(start)s THEN NULL
                        WHEN category='Other' THEN 'Others'
                        ELSE COALESCE(category, 'Needs category') END AS cat,
                   CASE WHEN date < %(start)s THEN NULL
                        WHEN %(start)s='' THEN left(date, 7) ELSE date END AS stamp,
                   SUM(COALESCE(exact_amount, amount::text::numeric)) AS amount
            FROM transactions
            WHERE date BETWEEN %(previous)s AND %(end)s
              AND bucket=%(pool)s AND direction='debit'
            GROUP BY 1, 2
            )
            SELECT cat, stamp, amount, earliest FROM grouped
            RIGHT JOIN (SELECT MIN(date) AS earliest FROM transactions
                        WHERE bucket=%(pool)s AND direction='debit') history ON TRUE
        """, dict(start=start, end=end, previous=previous, pool=bucket))
        rows = cur.fetchall()

    categories = {}
    amounts = {}
    prior = Decimal(0)
    undated = Decimal(0)
    for category, stamp, value, _ in rows:
        if value is None:
            continue
        if stamp is None:
            prior = value
            continue
        categories[category] = categories.get(category, 0) + value
        try:
            date.fromisoformat(stamp if start else stamp + '-01')
        except ValueError:
            undated += value
            continue
        amounts[stamp] = amounts.get(stamp, 0) + value

    labels = sorted(categories, key=lambda name: (-categories[name], name))
    values = [categories[label] for label in labels]
    total = sum(values, Decimal(0))
    comparison = None
    if start:
        # Do not equate time before the first recorded expense with zero spending.
        if not rows[0][3] or rows[0][3] > previous:
            comparison = {'status': 'incomplete'}
        else:
            comparison = dict(status='complete', prior=format(prior, 'f'),
                              difference=format(total - prior, 'f'))
    return jsonify(labels=labels, values=[float(v) for v in values], total=float(total),
                   exact_values=[format(v, 'f') for v in values], exact_total=format(total, 'f'),
                   days=days, pattern=spending_pattern(days, start, end, amounts),
                   undated=format(undated, 'f'), comparison=comparison)


# --- RECEIVE SMS ---
@app.route("/sms", methods=["POST"])
def handle_sms():
    if request.form:
        sms_text = request.form.get('sms', '')
    else:
        sms_text = request.data.decode("utf-8")
    
    print(f"📩 Extracted SMS: {sms_text}")
    
    data = parse_sms(sms_text)
    if not data:
        return "Could not parse SMS", 400
    
    with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
        transaction_id = pools.save_transaction(cur, data['date'], data['time'], data['amount'],
                                                data['direction'], data['bucket'], None)

    print(f"✅ Saved: Rs {data['amount']} on {data['date']} at {data['time']}")
    
    # Send push notification
    send_push_notification(data["amount"], data["date"], data["time"], transaction_id, data["direction"])
    
    return "Transaction saved!", 200

# --- CATEGORIZE PAGE (loaded when notification is tapped) ---
@app.route("/categorize")
def categorize_page():
    with open('categorize.html', 'r', encoding='utf-8') as f:
        return f.read().replace('__CATEGORIES__', json.dumps(pools.CATEGORIES))

# --- UPDATE CATEGORY (called from categorize page) ---
@app.route("/api/update_category", methods=["POST"])
def update_category():
    data = request.get_json()
    transaction_id = data.get('transaction_id')
    with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
        cur.execute("SELECT bucket FROM transactions WHERE id=%s AND direction='debit' FOR UPDATE",
                    (transaction_id,))
        row = cur.fetchone()
        if not row or not row[0]:
            return jsonify(error='Choose an expense pool first.'), 400
        try:
            category, description = pools.expense_details(row[0], data)
        except ValueError as error:
            return jsonify(error=str(error)), 400
        cur.execute("UPDATE transactions SET category=%s, description=%s WHERE id=%s",
                    (category, description, transaction_id))
    return jsonify(success=True)


@app.post('/api/bucket')
def change_bucket():
    data = request.get_json()
    bucket = data.get('bucket')
    if bucket not in pools.BUCKETS:
        return jsonify(error='Choose a pool.'), 400
    with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
        pools.lock_pools(cur)
        tx_id = data.get('transaction_id')
        cur.execute("""SELECT direction, bucket, category, description
                       FROM transactions WHERE id=%s FOR UPDATE""", (tx_id,))
        row = cur.fetchone()
        if not row:
            return jsonify(error='Transaction missing.'), 404
        direction, previous, category, description = row
        if direction == 'debit' and previous != bucket:
            if category not in pools.CATEGORIES[bucket] and category != 'Other':
                category, description = None, None
        cur.execute("""UPDATE transactions SET bucket=%s, category=%s, description=%s
                       WHERE id=%s""", (bucket, category, description, tx_id))
    return jsonify(success=True, bucket=bucket, category=category, description=description)


@app.get('/api/household')
def household_detail():
    """Reconcile the current balance against entries since setup, across all periods."""
    with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
        conn.set_session(isolation_level='REPEATABLE READ', readonly=True)
        balances = pools.available(cur)
        if balances is None:
            return jsonify(summary=None, transactions=[])
        cur.execute("""
            SELECT SUM(household) FILTER (WHERE kind='snapshot'),
                   COALESCE(SUM(household) FILTER (WHERE kind IN ('move','reversal') AND household>0),0),
                   COALESCE(SUM(household) FILTER (WHERE kind IN ('move','reversal') AND household<0),0),
                   COALESCE(SUM(household) FILTER (WHERE kind='correction'),0)
            FROM pool_events
        """)
        opening, incoming, outgoing, adjustments = cur.fetchone()
        with conn.cursor(cursor_factory=RealDictCursor) as rows:
            rows.execute("""SELECT id, date, time, direction, bucket, category, description,
                                   exact_amount AS amount FROM transactions
                            WHERE after_snapshot AND bucket='household'
                            ORDER BY date DESC, time DESC, id DESC""")
            transactions = rows.fetchall()
        credits = sum(t['amount'] for t in transactions if t['direction']=='credit')
        spent = sum(t['amount'] for t in transactions if t['direction']=='debit')
        return jsonify(summary=dict(opening=opening, credits=credits, funding=opening+credits,
                                    spent=spent, incoming=incoming, outgoing=outgoing,
                                    adjustments=adjustments, available=balances['household']),
                       transactions=transactions)


@app.route('/api/pools', methods=['GET', 'POST'])
def pool_settings():
    try:
        with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
            if request.method == 'POST':
                pools.record_event(cur, request.get_json())
            return jsonify(available=pools.available(cur), history=pools.history(cur))
    except ValueError as error:
        return jsonify(error=str(error)), 400


# --- GET SINGLE TRANSACTION (for categorize page) ---
@app.route("/api/transaction/<int:transaction_id>")
def get_transaction(transaction_id):
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM transactions WHERE id = %s", (transaction_id,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    
    if not row:
        return jsonify({"error": "Not found"}), 404
    if row["exact_amount"] is not None:
        row["amount"] = row["exact_amount"]
    return jsonify(row)

def cleanup_old_trash():
    """Delete trash items older than 36 hours."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            DELETE FROM deleted_transactions
            WHERE deleted_at < NOW() - INTERVAL '36 hours'
        """)
        count = cur.rowcount
        conn.commit()
        cur.close()
        conn.close()
        if count > 0:
            print(f"🧹 Cleaned up {count} old trash items")
    except Exception as e:
        print(f"Cleanup error: {e}")


@app.route("/api/transaction/<int:transaction_id>", methods=["DELETE"])
def delete_transaction(transaction_id):
    """Move a transaction to the trash."""
    conn = get_db_connection()
    cur = conn.cursor()
    pools.lock_pools(cur)
    cur.execute("""
        SELECT id, date, time, amount, category, direction, bucket, exact_amount, after_snapshot, description, created_at
        FROM transactions WHERE id = %s FOR UPDATE
    """, (transaction_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return jsonify({"error": "Not found"}), 404
    # Insert into trash
    cur.execute("""
        INSERT INTO deleted_transactions (original_id, date, time, amount, category, direction, bucket, exact_amount, after_snapshot, description, original_created_at, deleted_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
    """, row)
    # Remove from main table
    cur.execute("DELETE FROM transactions WHERE id = %s", (transaction_id,))
    conn.commit()
    cur.close()
    conn.close()
    print(f"🗑️ Moved transaction #{transaction_id} to trash")
    cleanup_old_trash()
    return jsonify({"success": True}), 200


@app.route("/api/deleted")
def list_deleted():
    """Return all non-expired deleted transactions."""
    cleanup_old_trash()
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("""
        SELECT id, original_id, date, time, COALESCE(exact_amount,amount::text::numeric) AS amount, category, direction, bucket, description, deleted_at
        FROM deleted_transactions
        ORDER BY deleted_at DESC
    """)
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route("/api/restore/<int:trash_id>", methods=["POST"])
def restore_transaction(trash_id):
    """Restore a deleted transaction."""
    conn = get_db_connection()
    cur = conn.cursor()
    pools.lock_pools(cur)
    cur.execute("""
        SELECT original_id, date, time, amount, category, direction, bucket, exact_amount, after_snapshot, description, original_created_at
        FROM deleted_transactions WHERE id = %s FOR UPDATE
    """, (trash_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return jsonify({"error": "Not found"}), 404
    cur.execute("""
        INSERT INTO transactions (id, date, time, amount, category, direction, bucket,
                                  exact_amount, after_snapshot, description, created_at)
        VALUES (COALESCE(%s, nextval(pg_get_serial_sequence('transactions','id'))),
                %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, CURRENT_TIMESTAMP))
    """, row)
    cur.execute("DELETE FROM deleted_transactions WHERE id = %s", (trash_id,))
    conn.commit()
    cur.close()
    conn.close()
    print(f"♻️ Restored transaction from trash")
    return jsonify({"success": True}), 200
# --- VIEW ---
@app.route("/view")
def view_transactions():
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SELECT * FROM transactions ORDER BY id DESC")
    rows = cur.fetchall()
    cur.close()
    conn.close()
    
    output = "<h1>📊 Transactions</h1><ul>"
    for row in rows:
        output += f"<li>#{row['id']} | Rs {row['amount']} | {row['date']} {row['time']} | Category: {row['category'] or 'Not set'}</li>"
    output += "</ul>"
    return output

# --- TEST ROUTE ---
@app.route("/test")
def test():
    print("🔍 Test route was hit!")
    return "Test OK!", 200

@app.route("/reset-push")
def reset_push():
    return """
    <!DOCTYPE html>
    <html><head>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Reset Push</title>
    <style>
      body { background:#0B0E14; color:#F5F6F8; font-family:-apple-system,sans-serif; padding:40px 20px; text-align:center; }
      h1 { font-size:20px; margin-bottom:20px; }
      p { color:#8E8E93; font-size:14px; margin-bottom:16px; line-height:1.5; }
      button { padding:14px 24px; background:#2563EB; color:#fff; border:none; border-radius:10px; font-size:15px; font-weight:600; margin-top:20px; cursor:pointer; }
    </style>
    </head><body>
    <h1>Reset Push Notifications</h1>
    <p id="status">Tap the button below to force-clear the subscription on this device.</p>
    <button onclick="reset()">Reset</button>
    <script>
      async function reset() {
        const status = document.getElementById('status');
        try {
          const regs = await navigator.serviceWorker.getRegistrations();
          for (const reg of regs) {
            const sub = await reg.pushManager.getSubscription();
            if (sub) await sub.unsubscribe();
            await reg.unregister();
          }
          status.textContent = 'Done. Now go back to the dashboard and reload.';
        } catch (err) {
          status.textContent = 'Error: ' + err.message;
        }
      }
    </script>
    </body></html>
    """

@app.route("/force-clear-subscriptions")
def force_clear_subs():
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute('DELETE FROM push_subscriptions')
    conn.commit()
    count = cur.rowcount
    cur.close()
    conn.close()
    return f"Deleted {count} subscriptions from server."

# --- DASHBOARD ---
@app.route("/dashboard")
def dashboard():
    with open('dashboard.html', 'r', encoding='utf-8') as file:
        return file.read().replace('__CATEGORIES__', json.dumps(pools.CATEGORIES))

# --- API TRANSACTIONS ---
@app.route("/api/transactions")
def api_transactions():
    """Return recent transactions for the dashboard list."""
    
    days = request.args.get('days', default=30, type=int)
    start, end = period_bounds(days)
    
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    
    cur.execute("""
    SELECT id, date, time, COALESCE(exact_amount,amount::text::numeric) AS amount,
           category, direction, bucket, description
    FROM transactions
    WHERE date BETWEEN %s AND %s AND bucket=%s
    ORDER BY date DESC, time DESC, id DESC
""", (start, end, request.args.get('bucket', 'personal')))
    
    rows = cur.fetchall()
    cur.close()
    conn.close()
    
    return jsonify(rows)

# --- ADD TRANSACTION ---
@app.route("/api/add_transaction", methods=["POST"])
def add_transaction():
    data = request.get_json()
    direction = data.get('direction', 'debit')
    date, time = data.get('date'), data.get('time')
    if direction not in ('credit', 'debit') or not date or not time:
        return jsonify(error='Choose a type, date and time.'), 400
    try:
        amount = pools.money(data.get('amount'))
    except ValueError as error:
        return jsonify(error=str(error)), 400
    bucket = data.get('bucket', 'auto' if direction == 'credit' else None)
    if direction == 'credit' and bucket == 'auto':
        bucket = pools.suggest_credit(amount)
    if bucket is not None and bucket not in pools.BUCKETS:
        return jsonify(error='Choose a pool.'), 400
    category = description = None
    if direction == 'debit' and bucket:
        try:
            category, description = pools.expense_details(bucket, data)
        except ValueError as error:
            return jsonify(error=str(error)), 400
    with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
        tx_id = pools.save_transaction(cur, date, time, amount, direction, bucket, category, description)
    return jsonify(success=True, id=tx_id, bucket=bucket)

# --- RUN SERVER ---
if __name__ == "__main__":
    initialize_database()
    print("🚀 Server is starting")
    app.run(host="0.0.0.0", port=5000, debug=True)

# --- RENDER DEPLOYMENT ---
initialize_database()
