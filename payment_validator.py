import sqlite3
import re

class PaymentValidator:
    def __init__(self, db_name="transactions.db"):
        self.conn = sqlite3.connect(db_name, check_same_thread=False)
        self.create_table()

    def create_table(self):
        with self.conn:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS used_fts (
                    ft_number TEXT PRIMARY KEY,
                    user_id INTEGER,
                    amount REAL,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)

    def is_valid_format(self, ft_number):
        # የቴሌብር ወይም የባንክ FT ቁጥር ፎርማት ማረጋገጫ (ለምሳሌ ከ8-15 ፊደልና ቁጥር)
        pattern = r"^[A-Za-z0-9]{8,15}$"
        return bool(re.match(pattern, ft_number.strip()))

    def check_and_save_ft(self, ft_number, user_id, amount=0.0):
        ft_clean = ft_number.strip().upper()

        # 1. ትክክለኛ ፎርማት መሆኑን ማረጋገጥ
        if not self.is_valid_format(ft_clean):
            return False, "❌ የተሳሳተ የFT ቁጥር ፎርማት ነው! እባክዎ ትክክለኛውን ቁጥር ያስገቡ።"

        # 2. ከዚህ በፊት ጥቅም ላይ መዋሉን (Duplicate) ማረጋገጥ
        cursor = self.conn.cursor()
        cursor.execute("SELECT user_id FROM used_fts WHERE ft_number = ?", (ft_clean,))
        existing = cursor.fetchone()

        if existing:
            if existing[0] == user_id:
                return False, "⚠️ ይህንን የFT ቁጥር ከዚህ በፊት ተጠቅመውበታል (Duplicate)!"
            else:
                return False, "🚫 ይህ የFT ቁጥር በሌላ ተጠቃሚ ቀድሞ ገብቷል!"

        # 3. አዲስ እና ትክክለኛ ከሆነ መመዝገብ
        try:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO used_fts (ft_number, user_id, amount) VALUES (?, ?, ?)",
                    (ft_clean, user_id, amount)
                )
            return True, "✅ የFT ቁጥሩ በትክክል ተረጋግጧል።"
        except sqlite3.IntegrityError:
            return False, "⚠️ ይህ የFT ቁጥር አስቀድሞ ተመዝግቧል።"
