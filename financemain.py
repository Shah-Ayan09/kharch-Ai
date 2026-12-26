from contextlib import closing
import pools
import sqlite3
import re
from flask import Flask, request, jsonify
import json
import os
from datetime import datetime, timedelta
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
        after_snapshot BOOLEAN NOT NULL DEFAULT FALSE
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
        after_snapshot BOOLEAN NOT NULL DEFAULT FALSE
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
        SELECT id, date, time, COALESCE(exact_amount,amount::text::numeric) AS amount, direction, bucket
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

# --- API SPENDING ---
@app.route("/api/spending")
def api_spending():
    days = request.args.get('days', default=30, type=int)
    cutoff_date = datetime.now() - timedelta(days=days)
    cutoff_str = cutoff_date.strftime('%Y-%m-%d') if days else ''
    
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
    SELECT COALESCE(category, 'Uncategorized') as cat, SUM(COALESCE(exact_amount,amount::text::numeric)) as total
    FROM transactions
    WHERE date >= %s AND bucket=%s AND direction='debit'
    GROUP BY cat
    ORDER BY total DESC
""", (cutoff_str, request.args.get('bucket', 'personal')))
    
    rows = cur.fetchall()
    cur.close()
    conn.close()
    
    total_spent = sum([row[1] for row in rows])
    data = {
        "labels": [row[0] for row in rows],
        "values": [float(row[1]) for row in rows],
        "total": float(total_spent),
        "days": days
    }
    return jsonify(data)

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
        return f.read()

# --- UPDATE CATEGORY (called from categorize page) ---
@app.route("/api/update_category", methods=["POST"])
def update_category():
    data = request.get_json()
    transaction_id = data.get('transaction_id')
    category = data.get('category')
    
    if not category:
        return jsonify(error='Choose a category.'), 400
    with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
        cur.execute("""UPDATE transactions SET category=%s
                       WHERE id=%s AND direction='debit' AND bucket IS NOT NULL""",
                    (category, transaction_id))
        if not cur.rowcount:
            return jsonify(error='Choose an expense pool first.'), 400
    return jsonify(success=True)


@app.post('/api/bucket')
def change_bucket():
    data = request.get_json()
    if data.get('bucket') not in pools.BUCKETS:
        return jsonify(error='Choose a pool.'), 400
    with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
        pools.lock_pools(cur)
        cur.execute('UPDATE transactions SET bucket=%s WHERE id=%s',
                    (data['bucket'], data.get('transaction_id')))
        if not cur.rowcount:
            return jsonify(error='Transaction missing.'), 404
    return jsonify(success=True)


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
        SELECT id, date, time, amount, category, direction, bucket, exact_amount, after_snapshot
        FROM transactions WHERE id = %s FOR UPDATE
    """, (transaction_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return jsonify({"error": "Not found"}), 404
    # Insert into trash
    cur.execute("""
        INSERT INTO deleted_transactions (original_id, date, time, amount, category, direction, bucket, exact_amount, after_snapshot, deleted_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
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
        SELECT id, original_id, date, time, COALESCE(exact_amount,amount::text::numeric) AS amount, category, direction, bucket, deleted_at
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
        SELECT date, time, amount, category, direction, bucket, exact_amount, after_snapshot
        FROM deleted_transactions WHERE id = %s FOR UPDATE
    """, (trash_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return jsonify({"error": "Not found"}), 404
    cur.execute("""
        INSERT INTO transactions (date, time, amount, category, direction, bucket, exact_amount, after_snapshot)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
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
        return file.read()

# --- API TRANSACTIONS ---
@app.route("/api/transactions")
def api_transactions():
    """Return recent transactions for the dashboard list."""
    
    days = request.args.get('days', default=30, type=int)
    cutoff_date = datetime.now() - timedelta(days=days)
    cutoff_str = cutoff_date.strftime('%Y-%m-%d') if days else ''
    
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    
    cur.execute("""
    SELECT id, date, time, COALESCE(exact_amount,amount::text::numeric) AS amount,
           category, direction, bucket
    FROM transactions
    WHERE date >= %s AND bucket=%s
    ORDER BY id DESC
""", (cutoff_str, request.args.get('bucket', 'personal')))
    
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
    category = data.get('category') if direction == 'debit' and bucket else None
    with closing(get_db_connection()) as conn, conn, conn.cursor() as cur:
        tx_id = pools.save_transaction(cur, date, time, amount, direction, bucket, category)
    return jsonify(success=True, id=tx_id, bucket=bucket)

# --- RUN SERVER ---
if __name__ == "__main__":
    initialize_database()
    print("🚀 Server is starting")
    app.run(host="0.0.0.0", port=5000, debug=True)

# --- RENDER DEPLOYMENT ---
initialize_database()
