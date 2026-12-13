from flask import Flask, render_template_string, request, redirect, url_for, flash, session, send_from_directory, abort
from flask_sqlalchemy import SQLAlchemy
import pyodbc
from datetime import datetime
from functools import wraps
import hashlib
import hmac
import base64
import re
import os

# 匯入準備資料的模組 (保留 F011)
from f011 import f011_prepare_review_data
# 匯入共用寄信模組 F100
from F100 import F100

app = Flask(__name__)
app.secret_key = "f010-secret"

# ==========================
# 自動尋找並讀取外層 Laravel .env 的 APP_KEY 與資料庫設定
# ==========================
try:
    from dotenv import load_dotenv, find_dotenv
    env_path = find_dotenv(usecwd=True)
    if not env_path:
        env_path = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../../.env'))
    load_dotenv(env_path)
except ImportError:
    pass

LARAVEL_APP_KEY_RAW = os.getenv("APP_KEY", "")

# 自動解碼，和 Laravel web.php 端的 $rawKey 一致
_key_b64 = LARAVEL_APP_KEY_RAW.replace("base64:", "")
LARAVEL_APP_KEY_BYTES = base64.b64decode(_key_b64) if _key_b64 else b""


# Laravel 登入頁網址（驗證失敗時導回去）
_app_url = os.getenv("APP_URL", "http://localhost:8000").rstrip("/")
LARAVEL_HOME_URL = f"{_app_url}/login"

# ==========================
# Token 驗證：確認從 Laravel 帶來的簽名是否合法
# ==========================
def _verify_token(emp_num: str, token: str, hour: str) -> bool:
    expected = hmac.new(
        LARAVEL_APP_KEY_BYTES,           # ✅ 用解碼後的 bytes，與 Laravel 一致
        f"{emp_num}|{hour}".encode(),
        hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, token)

# ==========================
# 登入保護裝飾器：未登入自動導回 Laravel
# ==========================
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "emp_num" not in session:
            return redirect(LARAVEL_HOME_URL)
        return f(*args, **kwargs)
    return decorated

import urllib.parse

# ==========================
# 資料庫連線設定（自動讀取 Laravel .env 的 DB_USERNAME / DB_PASSWORD）
# ==========================
_db_host = os.getenv("DB_HOST", "127.0.0.1")
_db_name = os.getenv("DB_DATABASE", "AIXHR")
_db_user = os.getenv("DB_USERNAME", "sa")
_db_pass = os.getenv("DB_PASSWORD", "")

# 將密碼進行 URL 編碼，把 @ 變成 %40，避免解析錯亂
safe_password = urllib.parse.quote_plus(_db_pass)

app.config['SQLALCHEMY_DATABASE_URI'] = (
    f"mssql+pyodbc://{_db_user}:{safe_password}@{_db_host}/{_db_name}?driver=ODBC+Driver+17+for+SQL+Server"
)
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)

# ==========================
# 共用 DB 連線 (統一使用 127.0.0.1 避免 IPv6 解析問題)
# ==========================
def _get_sa_conn_str() -> str:
    return (
        "DRIVER={ODBC Driver 17 for SQL Server};"
        f"SERVER={_db_host};"
        f"DATABASE={_db_name};"
        f"UID={_db_user};"
        f"PWD={_db_pass};"
        "TrustServerCertificate=yes;"
    )

# ==========================
# 參考文件（AI RAG 引用）本機儲存資料夾
# ==========================
# 優先讀取環境變數 HR_DATA_DIR，否則自動對應同目錄或 Laravel 根目錄下的 hr_data 資料夾
_default_hr_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "hr_data"))
if not os.path.exists(_default_hr_dir):
    _default_hr_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../hr_data"))

HR_DATA_DIR = os.getenv("HR_DATA_DIR", _default_hr_dir)


_POLICY_FILE_EXTS = (".pdf", ".xlsx", ".xls", ".docx", ".doc", ".csv")


def _find_policy_file(identifier: str):
    """
    在 HR_DATA_DIR 資料夾中，尋找檔名包含 identifier 的規章文件（支援 PDF/Excel/Word 等）。
    identifier 例如：差勤_030、人資QA集(修改版)
    """
    if not identifier:
        return None
    try:
        for fname in os.listdir(HR_DATA_DIR):
            if identifier in fname and fname.lower().endswith(_POLICY_FILE_EXTS):
                return fname
    except Exception:
        pass
    return None


@app.route("/ref_doc/<path:doc_label>")
def ref_doc(doc_label):
    """
    依照 AI 回答引用的文件標籤：
    - DOC_ 開頭：代表某份規章文件（PDF/Excel/Word），去 HR_DATA_DIR 資料夾找出對應檔案並開啟
    - FAQ_ 開頭：代表FAQ 與標準問答管理裡的一筆問答，不是實體檔案，改成查資料庫顯示該筆 Q&A
    """
    if doc_label.startswith("FAQ_"):
        faq_num = doc_label[len("FAQ_"):]
        return redirect(url_for("faq_item", faq_num=faq_num))

    identifier = doc_label
    if identifier.startswith("DOC_"):
        identifier = identifier[len("DOC_"):]
        identifier = re.sub(r"_第\d+頁$", "", identifier)

    filename = _find_policy_file(identifier)
    if not filename:
        abort(404, description=f"查無對應的參考文件：{doc_label}")

    return send_from_directory(HR_DATA_DIR, filename)


@app.route("/faq_item/<faq_num>")
def faq_item(faq_num):
    """顯示FAQ 與標準問答管理裡單一一筆問答內容（給 FAQ_ 類型的參考文件連結使用）"""
    row = None
    try:
        conn = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()
        # ★★★ 就是改下面這一行 SQL 查詢（原本只寫 WHERE faq_num = ?） ★★★
        cursor.execute(
            "SELECT faq_num, faq_question, faq_answer FROM dbo.faq WHERE CAST(faq_num AS NVARCHAR(50)) = ? OR faq_id = ?",
            (str(faq_num), str(faq_num))
        )
        row = cursor.fetchone()
        cursor.close()
        conn.close()
    except Exception:
        pass

    if not row:
        return f"查無FAQ 與標準問答：FAQ_{faq_num}", 404

    question = row[1] or ""
    answer = re.sub(r"<[^>]+>", "", row[2] or "").strip()

    html = """
    <!DOCTYPE html>
    <html lang="zh-TW">
    <head>
        <meta charset="UTF-8">
        <title>FAQ 與標準問答管理 - FAQ_{{ faq_num }}</title>
        {{ base_style|safe }}
    </head>
    <body>
    <div class="page-wrapper">
        <div class="page-shell" style="max-width:700px;">
            <div class="page-card">
                <div class="page-header">📌 FAQ 與標準問答管理（FAQ_{{ faq_num }}）</div>
                <div class="detail-body">
                    <div class="section-title">Q：問題</div>
                    <div class="content-box" style="margin-bottom:20px;">{{ question }}</div>
                    <div class="section-title">A：答案</div>
                    <div class="content-box">{{ answer }}</div>
                </div>
            </div>
        </div>
    </div>
    </body>
    </html>
    """
    return render_template_string(html, faq_num=faq_num, question=question, answer=answer, base_style=base_style)


# ==========================
# 分頁頁碼範圍計算（含省略號），效果比照 Laravel bootstrap-5 分頁
# ==========================
def _build_page_range(current: int, total_pages: int, window: int = 2):
    """
    回傳頁碼清單，超過範圍的地方用 None 代表省略號（...）。
    例如 current=1, total_pages=23 → [1,2,3,4,5, None, 22,23]
    """
    if total_pages <= 1:
        return [1]

    pages = set()
    pages.add(1)
    pages.add(total_pages)
    for p in range(current - window, current + window + 1):
        if 1 <= p <= total_pages:
            pages.add(p)

    sorted_pages = sorted(pages)
    result = []
    prev = None
    for p in sorted_pages:
        if prev is not None and p - prev > 1:
            result.append(None)
        result.append(p)
        prev = p
    return result


# ==========================
# AI 答案「找不到相關資料」判斷
# ==========================
_NO_DATA_KEYWORDS = [
    "無法提供", "無法找到", "無法補助",
    "沒有相關", "並無相關", "並未提及", "沒有提及", "沒有提到", "並未提到",
    "未在參考資料中提及", "尚無相關", "不能為你提供", "不能提供",
    "沒有規範相關資料", "並沒有提及相關", "無相關資訊",
]


def _is_no_data_answer(answer_text: str) -> bool:
    """
    偵測 AI 答案內容是否屬於「找不到相關資料 / 無法回答」的類型。
    ★ 只檢查答案「最後一句話（結論）」，避免像
      「...並沒有提及改變...因此，不需要申請在家工作」
      這種中間提到「沒有提及」、但最後仍給出明確結論的案例被誤判。
    """
    if not answer_text:
        return False
    text = answer_text.replace(" ", "").replace("\n", "")
    # 取最後一句話（用中文標點斷句，取最後一段非空的句子）
    import re as _re_local
    sentences = [s for s in _re_local.split(r"[。！？.!?]", text) if s.strip()]
    last_sentence = sentences[-1] if sentences else text
    return any(kw in last_sentence for kw in _NO_DATA_KEYWORDS)


# ==========================
# 分頁籤數量統計：待審核 / 通過 / 不通過 各自筆數
# ==========================
def _get_tab_counts(current_emp_num: str) -> dict:
    counts = {"pending": 0, "approved": 0, "rejected": 0}
    status_key_map = {"0": "pending", "1": "approved", "2": "rejected"}
    try:
        conn = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()
        cursor.execute("""
            SELECT review_status, COUNT(*)
            FROM dbo.problem_details_info
            WHERE emp_num = ?
              -- 🟢 新增：把專案申請排除在計數之外
              AND (answer_content NOT LIKE '【申請成立專案】%' OR answer_content IS NULL)
            GROUP BY review_status
        """, (current_emp_num,))
        for row in cursor.fetchall():
            key = status_key_map.get(str(row[0]).strip())
            if key:
                counts[key] = row[1]
        cursor.close()
        conn.close()
    except Exception:
        pass
    return counts

# ==========================
# 資料表模型
# ==========================
class Case(db.Model):
    __tablename__ = 'cases'
    __table_args__ = {'schema': 'dbo'}
    id                  = db.Column(db.Integer, primary_key=True)
    pro_num             = db.Column(db.Integer)
    employee_name       = db.Column(db.String(50))
    employee_department = db.Column(db.String(50))
    create_datetime     = db.Column(db.String(50))
    question_content    = db.Column(db.String(200))
    status              = db.Column(db.String(20))

# ==========================
# 共用樣式（與 Issue_list 同步的設計語言）
# ==========================
base_style = """
<style>
    /* 1. 強制清除留白 & 基礎設定 */
    *, *::before, *::after { box-sizing: border-box; }
    html, body { margin: 0; padding: 0; min-height: 100vh; background: #FAF8F5; color: #4A4036; font-family: 'Segoe UI', sans-serif; }

    /* 2. 滿版背景與卡片設定 */
    .page-wrapper { width: 100vw; min-height: 100vh; display: flex; flex-direction: column; align-items: center; justify-content: flex-start; padding: 40px 12px; background: #FAF8F5; }
    .page-shell { width: 100%; max-width: 1300px; display: flex; flex-direction: column; gap: 24px; }
    
    .page-card { width: 100%; background: #FFFFFF; border: 1px solid #EFE0CD; border-radius: 20px; overflow: hidden; box-shadow: 0 12px 32px rgba(199, 168, 149, 0.12); margin-bottom: 24px; }

    /* 3. 頁面標題 */
    .page-header { background: linear-gradient(135deg, #EFE0CD 0%, #FAF8F5 50%, rgba(199, 168, 149, 0.3) 100%); color: #4A4036; padding: 18px 24px; font-size: 24px; font-weight: 700; display: flex; align-items: center; gap: 12px; border-bottom: 1px solid #EFE0CD; }
    .page-header::before { content: ""; width: 8px; height: 22px; border-radius: 999px; background: #729387; }
    
    .header-badge { display: inline-flex; align-items: center; justify-content: center; min-width: 22px; height: 22px; border-radius: 11px; font-size: 13px; padding: 0 6px; margin-left: 8px; font-weight: 800; }
    .header-badge.pending { background: rgba(206, 157, 116, 0.15); color: #CE9D74; }
    .header-badge.approved { background: rgba(114, 147, 135, 0.15); color: #729387; }
    .header-badge.rejected { background: rgba(172, 98, 73, 0.15); color: #AC6249; }

    /* 4. 按鈕統一樣式 */
    .btn-morandi { height: 44px; padding: 0 20px; border-radius: 12px; font-size: 15px; font-weight: 700; display: inline-flex; align-items: center; justify-content: center; cursor: pointer; transition: all .3s ease; text-decoration: none; border: none; }
    .btn-home { background: #FAF8F5; color: #8A7F75; border: 1px solid #EFE0CD; border-radius: 999px; padding: 9px 20px; font-size: 14px; font-weight: 700; text-decoration: none; transition: all .3s ease; display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; flex-shrink: 0; }
    .btn-home:hover { background: #EFE0CD; color: #4A4036; transform: translateY(-2px); }
    
    /* 針對 F012 的按鈕 */
    .btn-morandi-primary { background: #729387; color: #FFFFFF; box-shadow: 0 4px 10px rgba(114, 147, 135, 0.2); }
    .btn-morandi-primary:hover { background: #5C796E; color: #FFFFFF; transform: translateY(-2px); box-shadow: 0 6px 14px rgba(114, 147, 135, 0.3); }
    .btn-morandi-secondary { background: #FFFFFF; color: #4A4036; border: 1px solid #CE9D74; }
    .btn-morandi-secondary:hover { background: rgba(239, 224, 205, 0.5); transform: translateY(-2px); }
    .btn-morandi-danger { background: #FFFFFF; color: #AC6249; border: 1px solid #AC6249; }
    .btn-morandi-danger:hover { background: #AC6249; color: #FFFFFF; transform: translateY(-2px); }
    .btn-morandi-tan { background: #CE9D74; color: #fff; box-shadow: 0 4px 10px rgba(206, 157, 116, .25); }
    .btn-morandi-tan:hover { background: #B98A5F; transform: translateY(-2px); }
    .btn-morandi-dark { background: #4A4036; color: #fff; }
    .btn-morandi-dark:hover { background: #332C25; transform: translateY(-2px); }

    /* 5. 麵包屑導覽 */
    .breadcrumb-nav { width: 100%; margin: 0 auto 12px auto; }
    .breadcrumb-list { list-style: none; padding: 0; margin: 0; display: flex; align-items: center; font-size: 15px; font-weight: 600; }
    .breadcrumb-item a { color: #8A7F75; text-decoration: none; transition: color 0.2s; }
    .breadcrumb-item a:hover { color: #729387; }
    .breadcrumb-separator { margin: 0 10px; color: #C7A895; }
    .breadcrumb-item.active, .breadcrumb-item.active a { color: #4A4036; font-weight: 700; }

    /* 6. 頁籤 (Tabs) 與徽章 */
    .top-bar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; flex-wrap: wrap; gap: 10px; }
    .tab-nav { display: flex; gap: 10px; flex-wrap: wrap; }
    .tab-link { padding: 10px 18px; border-radius: 10px; font-size: 15px; font-weight: 700; text-decoration: none; display: inline-flex; align-items: center; transition: all .3s; border: 1px solid transparent; }
    .tab-link.is-active { background: #729387; color: #FFFFFF; box-shadow: 0 4px 10px rgba(114, 147, 135, 0.2); }
    .tab-link.is-inactive { background: #FAF8F5; color: #8A7F75; border-color: #EFE0CD; }
    .tab-link.is-inactive:hover { background: #EFE0CD; color: #4A4036; border-color: #CE9D74; }
    
    .tab-badge { display: inline-flex; align-items: center; justify-content: center; min-width: 22px; height: 22px; border-radius: 11px; font-size: 13px; padding: 0 6px; margin-left: 8px; font-weight: 800; }
    .tab-link.is-active .tab-badge { background: rgba(255, 255, 255, 0.3); color: #FFF; }
    .tab-link.is-inactive .tab-badge { background: rgba(206, 157, 116, 0.15); color: #CE9D74; }

    /* 7. 表格樣式 */
    .table-wrapper { margin: 24px; border-radius: 12px; border: 1px solid #EFE0CD; overflow-x: auto; background: #FFFFFF; }
    .custom-table { width: 100%; border-collapse: collapse; min-width: 900px; margin: 0; table-layout: auto; }
    .custom-table thead th { background: #FAF8F5; color: #8A7F75; font-weight: 700; text-align: center; padding: 14px 16px; border-bottom: 1px solid #EFE0CD; font-size: 15px; white-space: nowrap; }
    .custom-table tbody td { color: #4A4036; padding: 14px 16px; text-align: center; border-bottom: 1px solid #FAF8F5; font-size: 15px; vertical-align: middle; }
    .custom-table tbody tr:last-child td { border-bottom: none; }
    .custom-table tbody tr:hover td { background: rgba(239, 224, 205, 0.15); }
    .wrap-text { white-space: normal !important; word-wrap: break-word; word-break: break-all; text-align: left; }
    .empty-row { padding: 40px !important; color: #8A7F75; font-weight: 600; text-align: center; white-space: normal !important; }

    /* 8. 表格內按鈕 */
    .btn-action { padding: 6px 14px; border-radius: 8px; font-size: 14px; font-weight: 700; text-decoration: none; border: 1px solid transparent; cursor: pointer; transition: all .3s; display: inline-flex; align-items: center; justify-content: center; white-space: nowrap; }
    .btn-action-view { background: #FAF8F5; color: #CE9D74; border-color: #CE9D74; }
    .btn-action-view:hover { background: #CE9D74; color: #FFFFFF; transform: translateY(-1px); }

    /* 9. 分頁 */
    .pagination { display: flex; list-style: none; padding: 0; margin: 8px auto 20px auto; gap: 0; justify-content: center; align-items: center; flex-wrap: wrap; width: calc(100% - 48px); }
    .page-link { display: inline-flex; align-items: center; justify-content: center; min-width: auto; height: auto; padding: 0.5rem 0.9rem; margin-left: -1px; border-radius: 0; border: 1px solid #EFE0CD; color: #4A4036; font-weight: 600; font-size: 15px; text-decoration: none; transition: all .2s ease; }
    .page-item:first-child .page-link { margin-left: 0; border-top-left-radius: 8px; border-bottom-left-radius: 8px; }
    .page-item:last-child .page-link { border-top-right-radius: 8px; border-bottom-right-radius: 8px; }
    .page-link:hover { background: #FAF8F5; color: #CE9D74; }
    .page-item.disabled .page-link { color: #C7A895; pointer-events: none; }
    .page-item.active .page-link { background: #729387; border-color: #729387; color: #fff; }
    .page-item.ellipsis .page-link { pointer-events: none; border-color: #EFE0CD; color: #C7A895; }
    .pagination-footer { text-align: center; color: #8A7F75; font-size: 15px; font-weight: 600; margin: 16px 24px 0; padding: 0; }

    /* F012 審核詳情頁專用 (對齊 Issue_list 顏色風格) */
    .detail-card { background: #FFFFFF; border: 1px solid #EFE0CD; border-radius: 20px; box-shadow: 0 12px 32px rgba(199, 168, 149, 0.12); margin: 0 auto 24px auto; overflow: hidden; width: 100%; max-width: 980px; }
    .detail-body { padding: 24px; }
    .detail-title { font-size: 24px; font-weight: 700; margin-bottom: 6px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; color: #4A4036; }
    .detail-meta { color: #8A7F75; font-size: 15px; margin-bottom: 16px; font-weight: 600; }
    .section-title { font-weight: 700; margin: 18px 0 8px; color: #4A4036; font-size: 16px; }
    .kv-table { width: 100%; table-layout: fixed; border-collapse: collapse; font-size: 15px; border: 1px solid #EFE0CD; border-radius: 12px; overflow: hidden; }
    .kv-table th, .kv-table td { border: 1px solid #EFE0CD; padding: 12px 16px; }
    .kv-table th { background: #FAF8F5; color: #8A7F75; font-weight: 700; white-space: nowrap; width: 120px; font-size: 15px; }
    .kv-table td { color: #4A4036; font-weight: 600; width: 40%; font-size: 15px; }
    .content-box { white-space: pre-wrap; background: #FAF8F5; border: 1px solid #EFE0CD; border-radius: 12px; padding: 16px; color: #4A4036; line-height: 1.6; font-weight: 600; }
    .tag-pill { display: inline-block; background: rgba(114, 147, 135, .12); color: #729387; border-radius: 8px; padding: 4px 12px; font-size: 13px; font-weight: 700; margin: 3px 3px 3px 0; }
    .ref-doc-line { margin: 0; padding: 4px 0; line-height: 1.6; font-weight: 600; }
    .ref-doc-line a { color: #CE9D74; font-weight: 600; text-decoration: none; }
    .ref-doc-line a:hover { color: #729387; text-decoration: underline; }
    .msg-box { background: rgba(206, 157, 116, .12); border: 1px solid rgba(206, 157, 116, .4); color: #4A4036; padding: 12px 16px; border-radius: 12px; margin: 0 auto 16px; font-size: 14px; font-weight: 600; max-width: 980px; }
    
    .action-row { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 18px; align-items: center; justify-content: space-between; border-top: 1px dashed #EFE0CD; padding-top: 20px; }

    .faq-item { margin-bottom: 12px; padding-bottom: 12px; border-bottom: 1px solid #FAF8F5; }
    .faq-item:last-child { border-bottom: none; margin-bottom: 0; padding-bottom: 0; }
    .faq-q { font-weight: 700; color: #4A4036; }
    .faq-a { color: #8A7F75; margin-top: 4px; font-weight: 600; }

    /* F015 與 全域訊息框專用 */
    .alert-m-success { background: rgba(114, 147, 135, .1); border: 1px solid rgba(114, 147, 135, .3); color: #729387; border-radius: 12px; padding: 16px 24px; padding-right: 48px; font-size: 15px; font-weight: 700; }
    .alert-m-danger { background: rgba(172, 98, 73, .1); border: 1px solid rgba(172, 98, 73, .3); color: #AC6249; border-radius: 12px; padding: 16px 24px; padding-right: 48px; font-size: 15px; font-weight: 700; }

    .checkbox-item { background: #FAF8F5; border: 1px solid #EFE0CD; border-radius: 10px; padding: 10px 14px; display: flex; align-items: center; gap: 8px; cursor: pointer; transition: all .2s ease; height: 100%; }
    .checkbox-item:hover { border-color: #CE9D74; background: #fff; }
    .checkbox-item input[type="checkbox"] { width: 18px; height: 18px; cursor: pointer; accent-color: #729387; flex-shrink: 0; }
    .checkbox-item span { color: #4A4036; font-weight: 600; font-size: 14px; }

    .quill-wrap .ql-toolbar.ql-snow { border: 1px solid #EFE0CD !important; border-radius: 12px 12px 0 0 !important; background: #FAF8F5 !important; }
    .quill-wrap .ql-container.ql-snow { border: 1px solid #EFE0CD !important; border-top: none !important; border-radius: 0 0 12px 12px !important; background: #fff; }
    .quill-wrap .ql-editor { color: #4A4036; font-family: 'Segoe UI', sans-serif; font-size: 15px; font-weight: 600; }
    .quill-wrap:focus-within .ql-toolbar.ql-snow, .quill-wrap:focus-within .ql-container.ql-snow { border-color: #729387 !important; }

    @media (max-width: 700px) {
        .custom-table { min-width: 700px; }
        .action-row { flex-direction: column; align-items: stretch; }
        .action-row .spacer { margin-left: 0; }
        .btn-morandi, .btn-action { width: 100%; text-align: center; }
        .kv-table th { width: auto; }
    }
</style>
"""

# ==========================
# F010：待審核清單
# ==========================
@app.route("/cases")
def f010_list():
    # 從 Laravel 跳轉進來時，帶有 emp_num + token + hour，先驗證後存入 session
    emp_num_param = request.args.get("emp_num", "")
    token         = request.args.get("token", "")
    hour          = request.args.get("hour", "")

    if emp_num_param and token and hour:
        if _verify_token(emp_num_param, token, hour):
            session["emp_num"] = emp_num_param
        else:
            return "驗證失敗，請重新從系統首頁進入。", 403

    # 未登入就擋回 Laravel
    if "emp_num" not in session:
        return redirect(LARAVEL_HOME_URL)

    current_emp_num = session["emp_num"]

    cases = []
    try:
        conn   = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()
        cursor.execute("""
            SELECT
                d.prob_detail_num   AS id,
                e.emp_name          AS employee_name,
                dep.dep_name        AS employee_department,
                m.send_datetime     AS create_datetime,
                d.question_content  AS question_content,
                d.emp_num           AS emp_num_r
            FROM dbo.problem_details_info d
            LEFT JOIN dbo.problem_management_info m  ON d.prob_num  = m.prob_num
            LEFT JOIN dbo.Employees e                ON m.emp_num_q = e.emp_num
            LEFT JOIN dbo.Department dep             ON e.dep_num   = dep.dep_num
            WHERE d.review_status = '0'
              AND d.emp_num = ?
              -- 🟢 新增：把專案申請從 AI 待辦案件管理隱藏
              AND (d.answer_content NOT LIKE '【申請成立專案】%' OR d.answer_content IS NULL)
            ORDER BY d.prob_detail_num DESC
        """, (current_emp_num,))
        for row in cursor.fetchall():
            cases.append({
                "id"                 : row.id,
                "employee_name"      : row.employee_name      or "",
                "employee_department": row.employee_department or "",
                "create_datetime"    : str(row.create_datetime)[:19] if row.create_datetime else "",
                "question_content"   : row.question_content   or "",
                "emp_num_r"          : row.emp_num_r           or "",
            })
        cursor.close()
        conn.close()
    except Exception as e:
        pass

    tab_counts = _get_tab_counts(current_emp_num)

    # 分頁處理
    per_page    = 15
    page        = int(request.args.get("page", 1))
    total       = len(cases)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page        = max(1, min(page, total_pages))
    paged_cases = cases[(page - 1) * per_page : page * per_page]

    html = """
    <!DOCTYPE html>
    <html lang="zh-TW">
    <head>
        <meta charset="UTF-8">
        <title> 待辦案件管理</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
        {{ base_style|safe }}
    </head>
    <body>
    <div class="page-wrapper">
        <div class="page-shell">

            <!-- 第一行：麵包屑與回首頁按鈕 -->
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; width: 100%;">
                <nav aria-label="breadcrumb" class="breadcrumb-nav" style="margin:0;">
                    <ol class="breadcrumb-list">
                        <li class="breadcrumb-item"><a href="http://{{ request.host.split(':')[0] }}:8000/home">首頁</a></li>
                        <li class="breadcrumb-separator">/</li>
                        <li class="breadcrumb-item active" aria-current="page">待辦案件管理</li>
                    </ol>
                </nav>
                <a href="http://{{ request.host.split(':')[0] }}:8000/home" class="btn-home">← 回首頁</a>
            </div>

            <!-- 🟢 新增這段：用來在清單頁面接收並清空通知，避免變成幽靈訊息 -->
            {% with messages = get_flashed_messages(with_categories=true) %}
                {% if messages %}
                <div style="width: 100%; margin-bottom: 16px;">
                    {% for category, message in messages %}
                        <div class="alert alert-dismissible fade show {{ 'alert-m-danger' if category == 'error' else 'alert-m-success' }}">
                            {{ message }}
                            <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
                        </div>
                    {% endfor %}
                </div>
                {% endif %}
            {% endwith %}

            <div class="page-card">
                <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:16px; padding:24px 24px 0;">
                    <div style="font-size:20px; font-weight:800; color:#4A4036; display: flex; align-items: center; gap: 6px;">
                         待辦案件管理
                        <span class="header-badge pending" style="margin-left: 0;">待審核</span>
                    </div>

                    <div class="tab-nav">
                        <span class="tab-link is-active">待辦案件管理<span class="tab-badge">{{ tab_counts.pending }}</span></span>
                        <a href="{{ url_for('approved_list') }}" class="tab-link is-inactive">通過信件清單<span class="tab-badge">{{ tab_counts.approved }}</span></a>
                        <a href="{{ url_for('rejected_list') }}" class="tab-link is-inactive">不通過信件清單<span class="tab-badge">{{ tab_counts.rejected }}</span></a>
                    </div>
                </div>

                <div class="table-wrapper">
                    <table class="custom-table">
                        <colgroup>
                            <col style="width:90px;">
                            <col style="width:90px;">
                            <col style="width:100px;">
                            <col style="width:170px;">
                            <col>
                            <col style="width:100px;">
                        </colgroup>
                        <thead>
                            <tr>
                                <th>問題單號</th>
                                <th>姓名</th>
                                <th>部門</th>
                                <th>時間</th>
                                <th>摘要</th>
                                <th>操作</th>
                            </tr>
                        </thead>
                        <tbody>
                        {% for c in paged_cases %}
                            <tr>
                                <td style="font-weight: 700; color: #729387;">{{ c.id }}</td>
                                <td style="font-weight: 600;">{{ c.employee_name }}</td>
                                <td style="font-weight: 600;">{{ c.employee_department }}</td>
                                <td style="font-size: 14px; color: #8A7F75;">{{ c.create_datetime }}</td>
                                <td class="wrap-text" style="font-weight: 600;">{{ c.question_content }}</td>
                                <td>
                                    <a href="{{ url_for('f012', prob_detail_num=c.id, emp_num_r=c.emp_num_r) }}"
                                        class="btn-action btn-action-view">檢視</a>
                                </td>
                            </tr>
                        {% else %}
                            <tr><td colspan="6" class="empty-row">目前沒有待審核資料</td></tr>
                        {% endfor %}
                        </tbody>
                    </table>
                </div>

                <!-- 分頁頁碼 -->
                {% if total_pages > 1 %}
                <p class="pagination-footer">顯示第 {{ (page - 1) * per_page + 1 }} 至 {{ [page * per_page, total] | min }} 項，共 {{ total }} 項結果</p>
                <ul class="pagination">
                    <li class="page-item {% if page == 1 %}disabled{% endif %}">
                        <a class="page-link" href="?page={{ page - 1 }}">‹</a>
                    </li>
                    {% for p in page_range %}
                        {% if p is none %}
                        <li class="page-item ellipsis"><span class="page-link">…</span></li>
                        {% else %}
                        <li class="page-item {% if p == page %}active{% endif %}">
                            <a class="page-link" href="?page={{ p }}">{{ p }}</a>
                        </li>
                        {% endif %}
                    {% endfor %}
                    <li class="page-item {% if page == total_pages %}disabled{% endif %}">
                        <a class="page-link" href="?page={{ page + 1 }}">›</a>
                    </li>
                </ul>
                {% endif %}
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/js/bootstrap.bundle.min.js"></script>
    </body>
    </html>
    """
    return render_template_string(html, paged_cases=paged_cases, page=page,
                                  total_pages=total_pages, total=total, base_style=base_style,
                                  tab_counts=tab_counts, page_range=_build_page_range(page, total_pages),
                                  per_page=per_page)


# ==================================================
# F012：核心審核介面
# ==================================================
@app.route("/review/<prob_detail_num>")
def f012(prob_detail_num):
    responsible_emp_num = request.args.get("emp_num_r", "")
    pkg = f011_prepare_review_data(prob_detail_num, responsible_emp_num)

    if pkg.get("status") == "fail":
        return f"F011 資料準備失敗：{pkg.get('error', '未知錯誤')}", 500

    problem     = pkg["problem"]
    employee    = pkg["employee"]    or {}
    responsible = pkg["responsible"] or {}
    faqs        = pkg["faqs"]        or []
    documents   = pkg["documents"]   or []

    # ==========================================
    # 🟢 職稱救援：透過 JOIN Functions 表格抓取正確職稱 (fun_name)
    # ==========================================
    try:
        conn_job = pyodbc.connect(_get_sa_conn_str())
        cursor_job = conn_job.cursor()
        
        sql_query = """
            SELECT f.fun_name 
            FROM dbo.Employees e
            LEFT JOIN dbo.Functions f ON e.fun_num = f.fun_num
            WHERE e.emp_email = ?
        """
        
        for emp_dict in [employee, responsible]:
            if emp_dict and emp_dict.get("emp_email"):
                cursor_job.execute(sql_query, emp_dict["emp_email"])
                row_job = cursor_job.fetchone()
                if row_job and row_job[0]:
                    emp_dict["job_title"] = row_job[0]
                    
        cursor_job.close()
        conn_job.close()
    except Exception:
        pass
    # ==========================================

    # ==========================================
    # 🟢 抓取 AI 答案與關鍵字 
    # ==========================================
    answer_content = ""
    keywords       = ""
    ref_docs       = ""
    try:
        conn   = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()
        cursor.execute(
            "SELECT answer_content, keywords, ref_docs FROM dbo.problem_details_info WHERE prob_detail_num = ?",
            prob_detail_num
        )
        row = cursor.fetchone()
        if row:
            answer_content = row[0] or ""
            keywords       = row[1] or ""
            ref_docs       = row[2] or ""
        cursor.close()
        conn.close()
    except Exception:
        pass

    html = """
    <!DOCTYPE html>
    <html lang="zh-TW">
    <head>
        <meta charset="UTF-8">
        <title>核心審核介面</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
        {{ base_style|safe }}
    </head>
    <body>
    <div class="page-wrapper">
    <div class="page-shell" style="max-width:980px; margin:0 auto;">

        <!-- 將麵包屑與按鈕放在同一行，並套用一致的樣式 -->
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; width: 100%;">
            <nav aria-label="breadcrumb" class="breadcrumb-nav" style="margin: 0;">
                 <ol class="breadcrumb-list">
                    <li class="breadcrumb-item"><a href="http://{{ request.host.split(':')[0] }}:8000/home">首頁</a></li>
                    <li class="breadcrumb-separator">/</li>
                    <li class="breadcrumb-item"><a href="{{ url_for('f010_list') }}">待辦案件管理</a></li>
                    <li class="breadcrumb-separator">/</li>
                    <li class="breadcrumb-item active" aria-current="page">核心審核介面</li>
                </ol>
            </nav>
        </div>

        {% with messages = get_flashed_messages(with_categories=true) %}
                {% if messages %}
                <div style="width: 100%; margin-bottom: 16px;">
                    {% for category, message in messages %}
                        <div class="alert alert-dismissible fade show {{ 'alert-m-danger' if category == 'error' else 'alert-m-success' }}">
                            {{ message }}
                            <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
                        </div>
                    {% endfor %}
                </div>
                {% endif %}
        {% endwith %}

        <div class="detail-card">
        <div class="page-header">
            核心審核介面
            <span class="header-badge {{ 'pending' if problem.review_status == '0' else ('approved' if problem.review_status == '1' else 'rejected') }}">
                {{ '待審核' if problem.review_status == '0' else ('已通過' if problem.review_status == '1' else '已人工修正') }}
            </span>
        </div>
        <div class="detail-body">
        <div class="detail-meta">問題單：{{ prob_detail_num }} ｜ 建立時間：{{ problem.created_at }}</div>

        <div class="section-title">👤 提問員工</div>
        <table class="kv-table">
            <tr>
            <th>姓名</th><td>{{ employee.emp_name or '—' }}</td>
            <th>部門</th><td>{{ employee.department_name or '—' }}</td>
            </tr>
            <tr>
            <th>職稱</th><td>{{ employee.job_title or '—' }}</td>
            <th>Email</th><td>{{ employee.emp_email or '—' }}</td>
            </tr>
        </table>

        <div class="section-title">🙋 負責員工</div>
        <table class="kv-table">
            <tr>
            <th>姓名</th><td>{{ responsible.emp_name or '—' }}</td>
            <th>部門</th><td>{{ responsible.department_name or '—' }}</td>
            </tr>
            <tr>
            <th>職稱</th><td>{{ responsible.job_title or '—' }}</td>
            <th>Email</th><td>{{ responsible.emp_email or '—' }}</td>
            </tr>
        </table>

        <div class="section-title">📩 問題摘要 </div>
        <div class="content-box">{{ problem.prob_content }}</div>

        <div class="section-title">🏷️ 關鍵字</div>
        <div>
            {% if keywords %}
            {% for kw in keywords.split(',') %}
                <span class="tag-pill">{{ kw.strip() }}</span>
            {% endfor %}
            {% else %}
            <span style="color:var(--m-placeholder);">（無關鍵字）</span>
            {% endif %}
        </div>

        <div class="section-title">🤖 AI 答案</div>
        <div class="content-box">{{ (answer_content if answer_content else "（尚無 AI 答案）") | safe }}</div>

        <div class="section-title">📄 參考文件</div>
        {% if ref_docs_list %}
            <div class="content-box">
            {%- for item in ref_docs_list %}
                <div class="ref-doc-line">📎 {%- if item.file_url %}<a href="{{ item.file_url }}" target="_blank" title="開啟參考內容">{{ item.label }}</a>{%- else %}<a href="http://localhost:8000/documents?doc_id={{ item.doc_id | urlencode }}" target="_blank" title="在文件庫中搜尋此文件">{{ item.label }}</a>{%- endif %}</div>
            {%- endfor %}
            </div>
        {% elif documents %}
            <div class="content-box">
            {% for doc in documents %}
            <div class="ref-doc-line">📎 <a href="{{ doc.doc_path }}" target="_blank">{{ doc.doc_title }}</a></div>
            {% endfor %}
            </div>
        {% else %}
            <div style="color:var(--m-label);">（無參考文件）</div>
        {% endif %}

        <div class="action-row">
            <!-- 左側：返回導覽 -->
            <div>
                <a class="btn-morandi btn-morandi-secondary" href="{{ url_for('f010_list') }}">返回待辦案件管理</a>
             </div>

            <!-- 右側：操作按鈕群組 -->
             <div style="display: flex; gap: 12px; align-items: center; flex-wrap: wrap;">

                <!-- 工具區 (次要操作) -->
                <a class="btn-morandi btn-morandi-secondary" href="{{ url_for('faq') }}?from=cases">📚 查看FAQ 與標準問答管理</a>
                <form method="post" action="{{ url_for('sync_faq', prob_detail_num=prob_detail_num) }}" style="margin: 0;">
                    <button class="btn-morandi btn-morandi-tan" type="submit">📌 同步存到FAQ 與標準問答管理</button>
                </form>

                {% if problem.review_status == '0' %}
                <!-- 視覺分隔線 -->
                <div style="width: 1px; height: 28px; background: #EFE0CD; margin: 0 4px;"></div>

                <!-- 審核決策區 (退件 / 不通過 / 通過) -->
                <form method="post" action="{{ url_for('return_to_general', prob_detail_num=prob_detail_num) }}" style="margin: 0;" onsubmit="return confirm('確定要退件嗎？此案件將改派為通用類別並交由該類別負責人處理。');">
                    <button class="btn-morandi btn-morandi-dark" type="submit">↩️ 退件</button>
                </form>
        
                <form method="post" action="{{ url_for('reject', prob_detail_num=prob_detail_num) }}" style="margin: 0;">
                    <button class="btn-morandi btn-morandi-danger" type="submit">❌ 不通過</button>
                </form>
        
                <form method="post" action="{{ url_for('approve', prob_detail_num=prob_detail_num) }}" style="margin: 0;">
                    <button class="btn-morandi btn-morandi-primary" type="submit">✅ 通過</button>
                </form>
                {% endif %}
            </div>
        </div>
        </div>
        </div>

        {% if faqs %}
        <div class="detail-card">
        <div class="detail-body">
        <div class="section-title">💡 相關 FAQ 推薦</div>
        {% for faq in faqs %}
            <div class="faq-item">
            <div class="faq-q">Q：{{ faq.faq_question }}</div>
            <div class="faq-a">A：{{ faq.faq_answer }}</div>
            </div>
        {% endfor %}
        </div>
        </div>
        {% endif %}

    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/js/bootstrap.bundle.min.js"></script>
    </body>
    </html>
    """
    import os as _os, re as _re
    ref_docs_list = []
    if ref_docs:
        for _doc in ref_docs.split(','):
            _doc = _doc.strip()
            if not _doc:
                continue
            _basename = _os.path.basename(_doc.replace('\\', '/'))
            _doc_id   = _re.split(r'\.pdf', _basename, flags=_re.IGNORECASE)[0]
            _item     = {"label": _doc, "doc_id": _doc_id, "file_url": None}

            # 1. FAQ_ 開頭：直接指向 /ref_doc/FAQ_xxx（進入你原本設計的 FAQ 單筆卡片頁）
            if _doc.startswith("FAQ_"):
                _item['file_url'] = url_for('ref_doc', doc_label=_doc)
                ref_docs_list.append(_item)
                continue

            # 2. DOC_ 或實體檔案：先去 HR_DATA_DIR 本機資料夾找
            _identifier = _doc
            if _identifier.startswith("DOC_"):
                _identifier = _identifier[len("DOC_"):]
                _identifier = _re.sub(r"_第\d+頁$", "", _identifier)

            if _find_policy_file(_identifier):
                _item['file_url'] = url_for('ref_doc', doc_label=_doc)
            else:
                # 本機找不到才查 dbo.documents
                try:
                    _conn2   = pyodbc.connect(_get_sa_conn_str())
                    _cursor2 = _conn2.cursor()
                    _cursor2.execute(
                        "SELECT TOP 1 doc_filepath FROM dbo.documents WHERE doc_id LIKE ?",
                        ('%' + _item['doc_id'] + '%',)
                    )
                    _row2 = _cursor2.fetchone()
                    if _row2 and _row2[0]:
                        _item['file_url'] = f"{_app_url}/storage/" + _row2[0].replace('\\', '/')
                    _cursor2.close()
                    _conn2.close()
                except Exception:
                    pass

            ref_docs_list.append(_item)

    return render_template_string(
        html,
        prob_detail_num     = prob_detail_num,
        problem             = problem,
        employee            = employee,
        responsible         = responsible,
        faqs                = faqs,
        documents           = documents,
        responsible_emp_num = responsible_emp_num,
        answer_content      = answer_content,
        keywords            = keywords,
        ref_docs            = ref_docs,
        ref_docs_list       = ref_docs_list,
        base_style          = base_style,
    )


# ==================================================
# 整合 F013 (更新審核通過) + F014 (即時寄信) 路由
# ==================================================
@app.route("/review/<prob_detail_num>/approve", methods=["POST"])
def approve(prob_detail_num):
    responsible_emp_num = request.args.get("emp_num_r", "")
    
    try:
        conn = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()

        cursor.execute("""
            SELECT 
                e.emp_email, 
                e.emp_name, 
                d.question_content, 
                d.answer_content
            FROM dbo.problem_details_info d
            LEFT JOIN dbo.problem_management_info m ON d.prob_num = m.prob_num
            LEFT JOIN dbo.Employees e ON m.emp_num_q = e.emp_num
            WHERE d.prob_detail_num = ?
        """, (prob_detail_num,))
                
        row = cursor.fetchone()
        if not row:
            flash(f"處理失敗：查無明細單號 {prob_detail_num}")
            return redirect(url_for("f012", prob_detail_num=prob_detail_num, emp_num_r=responsible_emp_num))
            
        emp_email      = row[0] if row[0] else ""
        emp_name       = row[1] if row[1] else "未知員工"
        prob_content   = row[2] if row[2] else "無摘要內容"
        answer_content = row[3] if row[3] else ""

        cursor.execute("""
            UPDATE dbo.problem_details_info
            SET review_status = '1',
                close_datetime = GETDATE()  
            WHERE prob_detail_num = ?
        """, (prob_detail_num,))

        try:
            cursor.execute("""
                UPDATE dbo.cases
                SET status = N'已通過'
                WHERE id = ?
            """, (prob_detail_num,))
        except Exception:
            pass

        cursor.execute("""
            INSERT INTO dbo.approved_record (
                prob_num, reply_content, remark
            )
            VALUES (?, ?, NULL)
        """, (prob_detail_num, answer_content))

        try:
            cursor.execute("""
                UPDATE dbo.reply_process_type_mgmt
                SET review_status = 1,
                    close_datetime = GETDATE(),
                    reply_datetime = GETDATE()
                WHERE process_id = ?
            """, (prob_detail_num,))
        except Exception:
            pass

        conn.commit()
        cursor.close()
        conn.close()

        if emp_email:
            today = datetime.now().strftime("%Y-%m-%d")
            F100.send("REPLY_APPROVED", {
                "email": emp_email,
                "emp_name": emp_name,
                "summary": prob_content,
                "ai_answer": answer_content,
                "date": today
            })
            flash("已標記：通過 ✅，並已自動發送審核通過信件給提問員工 📧")
        else:
            flash("已標記：通過 ✅，但查無提問員工信箱，無法發送信件。")

    except Exception as e:
        flash(f"處理失敗：伺服器錯誤 {str(e)}")

    return redirect(url_for("approved_list"))


# ==================================================
# F014：同步至 faqs 資料表
# ==================================================
@app.route("/review/<prob_detail_num>/sync", methods=["POST"])
def sync_faq(prob_detail_num):
    responsible_emp_num = request.args.get("emp_num_r", "")
    try:
        conn   = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()
        cursor.execute(
            "SELECT question_content, answer_content, qdc_num, dep_num, emp_num FROM dbo.problem_details_info WHERE prob_detail_num = ?",
            prob_detail_num
        )
        row = cursor.fetchone()
        if row and row[1]:
            q_text, a_text, qdc, dep, emp = row[0] or "", row[1], row[2] or 4, row[3] or 1, row[4] or 1

            # 先檢查是否已經同步過（faq_id 有唯一索引限制，重複同步要改成更新而不是新增）
            cursor.execute("SELECT COUNT(*) FROM dbo.faq WHERE faq_id = ?", (str(prob_detail_num),))
            already_exists = cursor.fetchone()[0] > 0

            if already_exists:
                flash("⚠️ 此問題先前已經同步過FAQ 與標準問答管理，不需重複儲存。")
            else:
                cursor.execute("""
                    INSERT INTO dbo.faq (faq_id, qdc_num, faq_question, faq_answer, dep_num, emp_num, create_date)
                    VALUES (?, ?, ?, ?, ?, ?, GETDATE())
                """, (str(prob_detail_num), qdc, q_text[:255], a_text[:255], dep, emp))
                conn.commit()
                flash("已成功同步到 FAQ 與標準問答管理 📌")
        else:
            flash("資料不足，無法同步。")
        cursor.close()
        conn.close()
    except Exception as e:
        flash(f"同步失敗：{e}")
    return redirect(url_for("f012", prob_detail_num=prob_detail_num, emp_num_r=responsible_emp_num))


# ==================================================
# FAQ 檢視頁面 (對齊 faqs 資料表)
# ==================================================
@app.route("/faq")
def faq():
    source = request.args.get("from", "cases")
    if source == "faqs":
        server_host = request.host.split(':')[0]
        back_url = f"http://{server_host}:8000/faqs"
    else:
        back_url = url_for("f010_list")

    faqs_data = []
    try:
        conn = pyodbc.connect(_get_sa_conn_str()); cursor = conn.cursor()
        cursor.execute("SELECT TOP 50 faq_num, faq_question, faq_answer FROM dbo.faq ORDER BY faq_num DESC")
        for row in cursor.fetchall():
            raw_answer = row.faq_answer or ""
            clean_answer = re.sub(r"<[^>]+>", "", raw_answer).strip()
            faqs_data.append({"faq_num": row.faq_num, "faq_question": row.faq_question or "", "faq_answer": clean_answer})
        cursor.close(); conn.close()
    except Exception: pass
    html = """
    <!DOCTYPE html>
    <html lang="zh-TW">
    <head>
        <meta charset="UTF-8">
        <title>FAQ 與標準問答管理</title>
        {{ base_style|safe }}
    </head>
    <body>
    <div class="page-wrapper">
        <div class="page-shell" style="max-width:900px;">

            <div class="top-bar" style="justify-content: flex-end;">
                <a href="{{ back_url }}" class="btn-home">← 回清單</a>
            </div>

            <div class="detail-card">
                <div class="page-header">
                    📚 FAQ 與標準問答管理（同步結果 - FAQS）
                </div>

                <div class="detail-body">
                    {% for f in faqs_data %}
                    <div class="content-box" style="margin-bottom:14px; white-space:normal; line-height:1.5;">
                        <div style="font-weight:700; color:#4A4036;">Q：{{ f.faq_question }}</div>
                        <div style="margin-top:6px; color:#4A4036;">A：{{ f.faq_answer }}</div>
                        <div style="font-size:12px; color:#8A7F75; margin-top:6px;">ID: #{{ f.faq_num }}</div>
                    </div>
                    {% else %}
                    <div class="empty-row">目前沒有FAQ 與標準問答資料</div>
                    {% endfor %}
                </div>
            </div>

        </div>
    </div>
    </body>
    </html>
    """
    return render_template_string(html, faqs_data=faqs_data, base_style=base_style, back_url=back_url)    


def _f015_get_status_text(status_code):
    mapping = {"0": "待審核", "1": "已通過", "2": "已人工修正"}
    return mapping.get(str(status_code), "未知")


def _f015_get_problem(prob_detail_num):
    conn = pyodbc.connect(_get_sa_conn_str())
    cursor = conn.cursor()
    cursor.execute("""
        SELECT
            d.prob_detail_num,
            d.question_content  AS mail_summary,
            d.answer_content    AS ai_answer,
            d.review_status,
            m.original_mail
        FROM dbo.problem_details_info d
        LEFT JOIN dbo.problem_management_info m ON d.prob_num = m.prob_num
        WHERE d.prob_detail_num = ?
    """, (prob_detail_num,))
    row = cursor.fetchone()
    cursor.close()
    conn.close()
    if not row:
        return None
    return {
        "prob_num":           row[0],
        "original_mail":      row[4] or "",
        "mail_summary":       row[1] or "",
        "ai_answer":          row[2] or "",
        "review_status":      row[3] or "",
        "review_status_text": _f015_get_status_text(row[3] or ""),
    }


def _f015_save_rejected_record(prob_detail_num, edited_answer, reject_reasons, feedback_note):
    reject_reasons_text = "、".join(reject_reasons) if reject_reasons else ""
    conn = pyodbc.connect(_get_sa_conn_str())
    cursor = conn.cursor()

    cursor.execute("""
        SELECT answer_content
        FROM dbo.problem_details_info
        WHERE prob_detail_num = ?
    """, (prob_detail_num,))
    row = cursor.fetchone()
    original_ai_answer = row[0] if row and row[0] else "無答案內容"

    cursor.execute("""
        INSERT INTO dbo.rejected_record
            (pro_num, reply_content, review_comment, corrected_reply, remark)
        VALUES (?, ?, ?, ?, ?)
    """, (
        prob_detail_num,
        original_ai_answer,
        reject_reasons_text or None,
        edited_answer,
        feedback_note or None,
    ))

    cursor.execute("""
        UPDATE dbo.problem_details_info
        SET review_status  = '2',
            answer_content = ?,
            close_datetime = GETDATE()
        WHERE prob_detail_num = ?
    """, (edited_answer, prob_detail_num))

    conn.commit()
    cursor.close()
    conn.close()


def f019_send_manual_reply(emp_email: str, emp_name: str, question_content: str, manual_answer: str, feedback_note: str = ""):
    today = datetime.now().strftime("%Y-%m-%d")
    F100.send("REPLY_REJECTED", {
        "email":            emp_email,
        "emp_name":         emp_name,
        "question_content": question_content,
        "manual_answer":    manual_answer,
        "feedback_note":    feedback_note,
        "date":             today,
    })


def send_ai_feedback_mail(to_email: str, emp_name: str, pro_num: int):
    today = datetime.now().strftime("%Y-%m-%d")
    F100.send("AI_FEEDBACK", {
        "email":    to_email,
        "emp_name": emp_name,
        "pro_num":  pro_num,
        "date":     today,
    })


def f017_reject_answer(prob_detail_num: str, manual_answer: str,
                        imp_items_map: dict, error_remark: str) -> dict:
    conn = pyodbc.connect(_get_sa_conn_str())
    cursor = conn.cursor()

    cursor.execute("""
        SELECT answer_content
        FROM dbo.problem_details_info
        WHERE prob_detail_num = ?
    """, (prob_detail_num,))
    row = cursor.fetchone()
    if not row:
        cursor.close(); conn.close()
        return {"status": "error", "message": f"查無明細單號: {prob_detail_num}"}
    original_ai_answer = row[0] if row[0] else "無答案內容"

    cursor.execute("""
        UPDATE dbo.problem_details_info
        SET review_status  = '2',
            answer_content = ?,
            close_datetime = GETDATE()
        WHERE prob_detail_num = ?
    """, (manual_answer, prob_detail_num,))

    cursor.execute("""
        INSERT INTO dbo.rejected_record (
            pro_num, reply_content, review_comment, corrected_reply, remark
        )
        OUTPUT INSERTED.rejected_num
        VALUES (?, ?, ?, ?, NULL)
    """, (
        prob_detail_num,
        original_ai_answer,
        error_remark or None,
        manual_answer,
    ))
    row2 = cursor.fetchone()
    rejected_num = row2[0] if row2 else None

    conn.commit()
    cursor.close()
    conn.close()

    if rejected_num:
        f018_record_ai_improvement(rejected_num, imp_items_map)

    return {"status": "success", "message": "已儲存不通過紀錄並完成改善明細紀錄"}


def f018_record_ai_improvement(rejected_num: int, imp_items_map: dict) -> dict:
    conn = pyodbc.connect(_get_sa_conn_str())
    cursor = conn.cursor()

    for imp_item_num, item_label in imp_items_map.items():
        cursor.execute("""
            INSERT INTO dbo.ai_improvement_detail (
                rejected_num, imp_detail_id, imp_item_num, remark
            )
            VALUES (?, NULL, ?, ?)
        """, (rejected_num, imp_item_num, item_label))

    conn.commit()
    cursor.close()
    conn.close()

    return {"status": "success", "message": f"已記錄 {len(imp_items_map)} 筆 AI 改善明細"}


@app.route("/review/<prob_detail_num>/reject", methods=["POST"])
def reject(prob_detail_num):
    try:
        conn   = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()
        cursor.execute("""
            SELECT er.emp_email, er.emp_name, d.prob_detail_num
            FROM dbo.problem_details_info d
            LEFT JOIN dbo.Employees er ON d.emp_num = er.emp_num
            WHERE d.prob_detail_num = ?
        """, (prob_detail_num,))
        row = cursor.fetchone()
        cursor.close(); conn.close()

        if row and row[0]:
            send_ai_feedback_mail(
                to_email = row[0],
                emp_name = row[1] or "負責人",
                pro_num  = row[2],
            )
    except Exception as e:
        flash(f"負責人通知信發送失敗：{e}", "warning")

    return redirect(url_for("f015_page", prob_num=prob_detail_num))


@app.route("/review/<prob_detail_num>/return_to_general", methods=["POST"])
def return_to_general(prob_detail_num):
    try:
        conn   = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()

        cursor.execute("""
            SELECT q.emp_num, e.emp_email, e.emp_name
            FROM dbo.Question_Doc_Category q
            LEFT JOIN dbo.Employees e ON q.emp_num = e.emp_num
            WHERE q.qdc_num = 12
        """)
        row = cursor.fetchone()

        if not row or not row[0]:
            cursor.close(); conn.close()
            flash("退件失敗：通用類別（qdc_num=12）目前未設定負責人，請先到「問題與文件類別管理」設定。", "warning")
            return redirect(url_for("f012", prob_detail_num=prob_detail_num))

        general_emp_num   = row[0]
        general_emp_email = row[1] or ""
        general_emp_name  = row[2] or "負責人"

        cursor.execute("""
            SELECT d.question_content, eq.emp_name
            FROM dbo.problem_details_info d
            LEFT JOIN dbo.problem_management_info m ON d.prob_num = m.prob_num
            LEFT JOIN dbo.Employees eq               ON m.emp_num_q = eq.emp_num
            WHERE d.prob_detail_num = ?
        """, (prob_detail_num,))
        info_row = cursor.fetchone()
        question_content = (info_row[0] if info_row else "") or ""
        asker_name        = (info_row[1] if info_row else "") or "未知員工"

        cursor.execute("""
            UPDATE dbo.problem_details_info
            SET qdc_num = 12, emp_num = ?
            WHERE prob_detail_num = ?
        """, (general_emp_num, prob_detail_num))
        conn.commit()
        cursor.close()
        conn.close()

        reject_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if general_emp_email:
            try:
                F100.send("REASSIGN_NOTIFY", {
                    "email":             general_emp_email,
                    "emp_name":          general_emp_name,
                    "prob_detail_num":   prob_detail_num,
                    "subject":           question_content,
                    "question_content":  question_content,
                    "asker_name":        asker_name,
                    "reject_time":       reject_time,
                })
            except Exception as mail_err:
                flash(f"問題單 {prob_detail_num} 已退件改派，但通知信發送失敗：{mail_err}", "warning")

        flash(f"問題單 {prob_detail_num} 已退件，改派為通用類別並指派給負責人。", "success")
    except Exception as e:
        flash(f"退件失敗：{e}", "warning")
        return redirect(url_for("f012", prob_detail_num=prob_detail_num))

    return redirect(url_for("f010_list"))



@app.route("/f015/<prob_num>", methods=["GET"])
def f015_page(prob_num):
    problem = _f015_get_problem(prob_num)
    if not problem:
        return f"查無案件：prob_detail_num = {prob_num}", 404

    improvement_items = []
    try:
        conn   = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()
        cursor.execute("""
            SELECT imp_item_num, imp_item_id, imp_item_description
            FROM dbo.ImprovementItems
            WHERE imp_item_status = 1
            ORDER BY imp_item_num
        """)
        for row in cursor.fetchall():
            improvement_items.append({
                "num":  row[0],
                "id":   row[1] or "",
                "desc": row[2] or "",
            })
        cursor.close()
        conn.close()
    except Exception:
        pass

    html = """
    <!DOCTYPE html>
    <html lang="zh-Hant">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>人工回覆與回饋</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
        <link href="https://cdn.quilljs.com/1.3.6/quill.snow.css" rel="stylesheet">
        {{ base_style|safe }}
    </head>
    <body>
    <div class="page-wrapper">
    <div class="page-shell" style="max-width:980px;">

        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; width: 100%;">
            <nav aria-label="breadcrumb" class="breadcrumb-nav" style="margin: 0;">
                <ol class="breadcrumb-list">
                    <li class="breadcrumb-item"><a href="http://{{ request.host.split(':')[0] }}:8000/home">首頁</a></li>
                    <li class="breadcrumb-separator">/</li>
                    <li class="breadcrumb-item"><a href="{{ url_for('f010_list') }}">待辦案件管理</a></li>
                    <li class="breadcrumb-separator">/</li>
                    <li class="breadcrumb-item active" aria-current="page">人工回覆與回饋</li>
                </ol>
            </nav>
            <a href="{{ url_for('f010_list') }}" class="btn-home">← 返回待辦案件管理</a>
        </div>

        {% with messages = get_flashed_messages(with_categories=true) %}
                {% if messages %}
                <div style="width: 100%; margin-bottom: 16px;">
                    {% for category, message in messages %}
                        <div class="alert alert-dismissible fade show {{ 'alert-m-danger' if category == 'error' else 'alert-m-success' }}">
                            {{ message }}
                            <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
                        </div>
                    {% endfor %}
                </div>
                {% endif %}
        {% endwith %}

        <div class="detail-card">
            <div class="page-header">人工回覆與回饋</div>
            <div class="detail-body">
                <div class="detail-meta">
                    案件編號：{{ problem["prob_num"] }} ｜ 審核狀態：
                    <span class="header-badge {{ 'pending' if problem['review_status'] == '0' else ('approved' if problem['review_status'] == '1' else 'rejected') }}">{{ problem["review_status_text"] }}</span>
                </div>

                <div class="section-title">📩 原始問題</div>
                <div class="content-box" style="margin-bottom:16px;">{{ problem["original_mail"] or "（無原始郵件內容）" }}</div>

                <div class="section-title">📝 問題摘要</div>
                <div class="content-box" style="margin-bottom:16px;">{{ problem["mail_summary"] or "（無摘要）" }}</div>

                <form method="POST" action="{{ url_for('f015_submit') }}" id="f015Form">
                    <input type="hidden" name="prob_num" value="{{ problem['prob_num'] }}">
                    <input type="hidden" name="edited_answer" id="edited_answer_input">
                    <input type="hidden" name="feedback_note" id="feedback_note_input">

                    <div class="section-title">🤖 AI 原始回答（可編輯後送出）</div>
                    <div class="quill-wrap" style="margin-bottom:16px;">
                        <div id="toolbar_answer">
                            <span class="ql-formats">
                                <button class="ql-bold"></button>
                                <button class="ql-italic"></button>
                                <button class="ql-underline"></button>
                                <button class="ql-strike"></button>
                            </span>
                            <span class="ql-formats">
                                <select class="ql-color"></select>
                                <select class="ql-background"></select>
                            </span>
                            <span class="ql-formats">
                                <select class="ql-size">
                                    <option value="small">小</option>
                                    <option selected>標準</option>
                                    <option value="large">大</option>
                                    <option value="huge">超大</option>
                                </select>
                            </span>
                            <span class="ql-formats">
                                <button class="ql-list" value="ordered"></button>
                                <button class="ql-list" value="bullet"></button>
                            </span>
                            <span class="ql-formats">
                                <button class="ql-link"></button>
                                <button class="ql-clean"></button>
                            </span>
                        </div>
                        <div id="editor_answer" style="min-height:150px;">{{ problem["ai_answer"] | safe }}</div>
                    </div>

                    <div class="section-title">🔲 AI 回饋表單（否決原因，可複選）</div>
                    <div class="row g-2 mb-3">
                        {% if improvement_items %}
                            {% for item in improvement_items %}
                            <div class="col-md-4">
                                <label class="checkbox-item">
                                    <input type="checkbox" name="reject_reasons" value="{{ item.num }}">
                                    <span>
                                        {% if item.id %}<span style="color:#8A7F75; margin-right:4px; font-size:12px;">[{{ item.id }}]</span>{% endif %}
                                        {{ item.desc }}
                                    </span>
                                </label>
                            </div>
                            {% endfor %}
                        {% else %}
                            <div class="col-12" style="color:#8A7F75;">（尚無啟用中的改善項目）</div>
                        {% endif %}
                    </div>

                    <div class="section-title">💬 補充說明</div>
                    <div class="quill-wrap" style="margin-bottom:16px;">
                        <div id="toolbar_note">
                            <span class="ql-formats">
                                <button class="ql-bold"></button>
                                <button class="ql-italic"></button>
                                <button class="ql-underline"></button>
                            </span>
                            <span class="ql-formats">
                                <select class="ql-color"></select>
                            </span>
                            <span class="ql-formats">
                                <button class="ql-list" value="ordered"></button>
                                <button class="ql-list" value="bullet"></button>
                            </span>
                            <span class="ql-formats">
                                <button class="ql-clean"></button>
                            </span>
                        </div>
                        <div id="editor_note" style="min-height:100px;" data-placeholder="例如：AI 回答引用了舊制度，請依最新規則修正。"></div>
                    </div>

                    <div class="action-row" style="justify-content: space-between;">
                        <!-- 左側返回按鈕 -->
                        <div>
                            <a href="{{ url_for('f012', prob_detail_num=problem['prob_num']) }}"
                               class="btn-morandi btn-morandi-secondary">返回待辦案件管理</a>
                        </div>
                        
                        <!-- 右側操作按鈕 -->
                        <div style="display: flex; gap: 12px;">
                            <!-- 🟢 新增：申請成立專案按鈕 (傳遞 action_type=project) -->
                            <button type="submit" name="action_type" value="project" class="btn-morandi btn-morandi-tan" onclick="return syncAndCheckProject()">申請成立專案</button>
                            
                            <!-- 🔴 原有：送出回覆按鈕 (傳遞 action_type=reply) -->
                            <button type="submit" name="action_type" value="reply" class="btn-morandi btn-morandi-danger" onclick="return syncAndCheck()">送出回覆</button>
                        </div>
                    </div>
                </form>
                <script src="https://cdn.quilljs.com/1.3.6/quill.min.js"></script>
                <script>
                var quillAnswer = new Quill('#editor_answer', {
                    modules: { toolbar: '#toolbar_answer' },
                    theme: 'snow'
                });

                var quillNote = new Quill('#editor_note', {
                    modules: { toolbar: '#toolbar_note' },
                    theme: 'snow',
                    placeholder: '例如：AI 回答引用了舊制度，請依最新規則修正。'
                });

                // 原有的送出回覆驗證（嚴格檢查）
                function syncAndCheck() {
                    var checked = document.querySelectorAll('input[name="reject_reasons"]:checked');
                    if (checked.length === 0) {
                        alert('請勾選 AI 回饋表單的否決原因');
                        return false;
                    }
                    if (quillAnswer.getText().trim().length === 0) {
                        alert('請填寫 AI 原始回答內容');
                        return false;
                    }
                    document.getElementById('edited_answer_input').value = quillAnswer.root.innerHTML;
                    document.getElementById('feedback_note_input').value = quillNote.root.innerHTML;
                    return true;
                }

                // 🟢 新增：申請專案的驗證（不需要強迫勾選否決原因）
                function syncAndCheckProject() {
                    document.getElementById('edited_answer_input').value = quillAnswer.root.innerHTML;
                    document.getElementById('feedback_note_input').value = quillNote.root.innerHTML;
                    return true;
                }
                </script>
            </div>
        </div>
    </div>

    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/js/bootstrap.bundle.min.js"></script>
    </body>
    </html>
    """
    return render_template_string(html, problem=problem, improvement_items=improvement_items, base_style=base_style)


@app.route("/f015/submit", methods=["POST"])
def f015_submit():
    prob_num_raw      = request.form.get("prob_num", "")
    prob_num          = int(prob_num_raw) if prob_num_raw.isdigit() else None
    edited_answer     = request.form.get("edited_answer", "").strip()
    reject_item_nums  = request.form.getlist("reject_reasons")
    feedback_note     = request.form.get("feedback_note", "").strip()
    error_remark      = request.form.get("error_remark", "").strip()
    
    # 🟢 取得按鈕動作類型（預設為 reply）
    action_type       = request.form.get("action_type", "reply")

    if not prob_num:
        flash("案件編號缺失", "error")
        return redirect(url_for("f010_list"))

    # ==========================================
    # 🟢 判斷一：如果是點擊「申請成立專案」
    # ==========================================
    if action_type == "project":
        try:
            conn = pyodbc.connect(_get_sa_conn_str())
            cursor = conn.cursor()
            
            # 1. 動態抓取專案指派人的 emp_num
            cursor.execute("""
                SELECT emp_num 
                FROM dbo.system_default_config 
                WHERE setting_type = 'DEFAULT_PROJECT_OWNER' AND status = 'Y'
            """)
            assigner_row = cursor.fetchone()
            assigner_emp_num = assigner_row[0] if assigner_row and assigner_row[0] else 2 
            
            # 2. 撈出細項原本的 question_content、question_summary 與 qdc_num
            cursor.execute("""
                SELECT question_content, question_summary, qdc_num
                FROM dbo.problem_details_info
                WHERE prob_detail_num = ?
            """, (str(prob_num),))
            detail_row = cursor.fetchone()
            orig_question = detail_row[0] if detail_row and detail_row[0] else ""
            orig_summary  = (detail_row[1] if detail_row and detail_row[1] else orig_question)[:255]
            orig_qdc_num  = detail_row[2] if detail_row and detail_row[2] else None

            apply_note = f"【申請成立專案】<br>{feedback_note}" if feedback_note else "【申請成立專案】"
            
            # 3. 更新細項表：將 review_status 設為 '3'（專案中），直接移出待指派清單
            cursor.execute("""
                UPDATE dbo.problem_details_info
                SET review_status    = '3',
                    answer_status    = '0',
                    question_summary = ?,
                    answer_content   = ?,
                    emp_num          = ?,
                    assigned_emp_num = ?
                WHERE prob_detail_num = ?
            """, (orig_summary, apply_note, assigner_emp_num, assigner_emp_num, str(prob_num)))

            # 4. 寫入 dbo.project_info（不給 project_id，由 SQL Server 自動生成流水號）
            cursor.execute("""
                IF NOT EXISTS (SELECT 1 FROM dbo.project_info WHERE prob_detail_num = ?)
                BEGIN
                    INSERT INTO dbo.project_info (prob_detail_num, project_owner, created_at, qdc_num)
                    VALUES (?, ?, GETDATE(), ?)
                END
            """, (int(prob_num), int(prob_num), int(assigner_emp_num), orig_qdc_num))
            
            conn.commit()
            cursor.close()
            conn.close()
            
            flash("已送出專案申請，案件已移交至專案指派人清單，請等候評估。", "success")
            return redirect(url_for("f010_list"))
            
        except Exception as e:
            flash(f"專案申請失敗：{e}", "error")
            return redirect(url_for("f015_page", prob_num=prob_num))
        
    # ==========================================
    # 🔴 判斷二：如果是點擊「送出回覆」（原有邏輯往下走）
    # ==========================================
    nums_int = []
    imp_items_map = {}
    if reject_item_nums:
        try:
            nums_int = [int(n) for n in reject_item_nums if str(n).isdigit()]
            conn   = pyodbc.connect(_get_sa_conn_str())
            cursor = conn.cursor()
            placeholders = ",".join(["?"] * len(nums_int))
            cursor.execute(
                f"SELECT imp_item_num, imp_item_id, imp_item_description "
                f"FROM dbo.ImprovementItems WHERE imp_item_num IN ({placeholders}) ORDER BY imp_item_num",
                nums_int
            )
            rows = cursor.fetchall()
            cursor.close(); conn.close()
            reasons_parts = []
            for r in rows:
                label = f"[{r[1]}] {r[2]}" if r[1] else r[2]
                is_other = "其他" in (r[2] or "")
                if is_other and feedback_note:
                    imp_items_map[r[0]] = f"{label}：{feedback_note}"
                else:
                    imp_items_map[r[0]] = label
                reasons_parts.append(label)
            reasons_str = "、".join(reasons_parts)
            error_remark = f"[否決原因：{reasons_str}] {error_remark}".strip()
        except Exception:
            nums_int = []

    if not prob_num:
        flash("案件編號缺失", "error")
        return redirect(url_for("f010_list"))

    if not edited_answer:
        flash("人工回覆內容不可為空", "error")
        return redirect(url_for("f015_page", prob_num=prob_num))

    try:
        result = f017_reject_answer(
            prob_detail_num = str(prob_num),
            manual_answer   = edited_answer,
            imp_items_map   = imp_items_map if imp_items_map else {1: feedback_note or ""},
            error_remark    = error_remark or feedback_note,
        )
        if result["status"] == "success":
            try:
                conn = pyodbc.connect(_get_sa_conn_str())
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT
                        eq.emp_email        AS asker_email,
                        eq.emp_name         AS asker_name,
                        d.question_content  AS question_content,
                        er.emp_email        AS resp_email,
                        er.emp_name         AS resp_name,
                        d.prob_detail_num   AS pro_num
                    FROM dbo.problem_details_info d
                    LEFT JOIN dbo.problem_management_info m  ON d.prob_num    = m.prob_num
                    LEFT JOIN dbo.Employees eq               ON m.emp_num_q   = eq.emp_num
                    LEFT JOIN dbo.Employees er               ON d.emp_num     = er.emp_num
                    WHERE d.prob_detail_num = ?
                """, (str(prob_num),))
                row = cursor.fetchone()
                cursor.close(); conn.close()

                sent_msgs = []

                if row:
                    asker_email      = row[0] or ""
                    asker_name       = row[1] or "員工"
                    question_content = row[2] or "無問題內容"
                    resp_email       = row[3] or ""
                    resp_name        = row[4] or "負責人"
                    pro_num_val      = row[5]

                    if asker_email:
                        f019_send_manual_reply(
                            emp_email        = asker_email,
                            emp_name         = asker_name,
                            question_content = question_content,
                            manual_answer    = edited_answer,
                            feedback_note    = feedback_note,
                        )
                        sent_msgs.append("退件通知信已寄送給提問員工 📧")

                    if resp_email:
                        send_ai_feedback_mail(
                            to_email  = resp_email,
                            emp_name  = resp_name,
                            pro_num   = pro_num_val,
                        )
                        sent_msgs.append("AI 回饋通知信已寄送給負責人 📩")

                if sent_msgs:
                    flash(f"送出成功，已完成紀錄與 AI 改善明細，{'  /  '.join(sent_msgs)}", "success")
                else:
                    flash("送出成功，已完成紀錄與 AI 改善明細（查無信箱，未寄信）", "success")

            except Exception as mail_err:
                flash(f"紀錄已儲存，但寄信失敗：{mail_err}", "warning")
        else:
            flash(f"送出失敗：{result['message']}", "error")
    except Exception as e:
        flash(f"送出失敗：{str(e)}", "error")

    return redirect(url_for("f015_page", prob_num=prob_num))


@app.route("/cases/<prob_detail_num>/quick-reject", methods=["POST"])
def quick_reject(prob_detail_num):
    try:
        conn = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()

        cursor.execute("""
            SELECT question_content, answer_content
            FROM dbo.problem_details_info
            WHERE prob_detail_num = ?
        """, (prob_detail_num,))
        row = cursor.fetchone()

        question_content = row[0] if row and row[0] else ""
        answer_content   = row[1] if row and row[1] else "無答案內容"

        cursor.execute("""
            UPDATE dbo.problem_details_info
            SET review_status = '2',
                close_datetime = GETDATE()
            WHERE prob_detail_num = ?
        """, (prob_detail_num,))

        try:
            cursor.execute("""
                UPDATE dbo.cases
                SET status = N'不通過'
                WHERE id = ?
            """, (prob_detail_num,))
        except Exception:
            pass

        try:
            cursor.execute("""
                INSERT INTO dbo.rejected_record
                    (pro_num, reply_content, review_comment, corrected_reply, remark)
                VALUES (?, ?, ?, ?, ?)
            """, (
                prob_detail_num,
                answer_content,
                '從待辦案件管理直接點選不通過',
                answer_content,
                question_content
            ))
        except Exception:
            pass

        conn.commit()
        cursor.close()
        conn.close()

        flash("已標記為不通過 ❌")

    except Exception as e:
        flash(f"不通過處理失敗：{e}")

    return redirect(url_for("rejected_list"))


# ==================================================
# F016：通過信件清單
# ==================================================
@app.route("/approved")
def approved_list():
    if "emp_num" not in session:
        return redirect(LARAVEL_HOME_URL)

    current_emp_num = session["emp_num"]
    approved_cases = []
    emp_num_map = {}

    try:
        conn = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()

        cursor.execute("""
            SELECT
                d.prob_detail_num,
                ISNULL(c.employee_name, '') AS employee_name,
                ISNULL(c.employee_department, '') AS employee_department,
                ISNULL(CONVERT(varchar(19), d.close_datetime, 120), ISNULL(c.create_datetime, '')) AS show_time,
                ISNULL(d.question_content, ISNULL(c.question_content, '')) AS question_content,
                ISNULL(d.emp_num, '') AS responsible_emp_num
            FROM dbo.problem_details_info d
            LEFT JOIN dbo.cases c ON c.id = d.prob_detail_num
            WHERE d.review_status = '1'
              AND d.emp_num = ?
            ORDER BY d.prob_detail_num DESC
        """, (current_emp_num,))

        for row in cursor.fetchall():
            approved_cases.append({
                "id": row[0],
                "employee_name": row[1] or "",
                "employee_department": row[2] or "",
                "time": row[3] or "",
                "question_content": row[4] or ""
            })
            emp_num_map[row[0]] = row[5] or ""

        cursor.close()
        conn.close()

    except Exception as e:
        return f"讀取通過信件清單失敗：{e}"

    tab_counts = _get_tab_counts(current_emp_num)

    per_page    = 15
    page        = int(request.args.get("page", 1))
    total       = len(approved_cases)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page        = max(1, min(page, total_pages))
    paged_cases = approved_cases[(page - 1) * per_page : page * per_page]

    html = """
    <!DOCTYPE html>
    <html lang="zh-TW">
    <head>
        <meta charset="UTF-8">
        <title>通過信件清單</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
        {{ base_style|safe }}
    </head>
    <body>
    <div class="page-wrapper">
        <div class="page-shell">

            <!-- 第一行：麵包屑與回首頁按鈕 -->
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; width: 100%;">
                <nav aria-label="breadcrumb" class="breadcrumb-nav" style="margin: 0;">
                    <ol class="breadcrumb-list">
                        <li class="breadcrumb-item"><a href="http://{{ request.host.split(':')[0] }}:8000/home">首頁</a></li>
                        <li class="breadcrumb-separator">/</li>
                        <li class="breadcrumb-item active" aria-current="page">通過信件清單</li>
                    </ol>
                </nav>
                <a href="http://{{ request.host.split(':')[0] }}:8000/home" class="btn-home">← 回首頁</a>
            </div>

            <!-- 🟢 補上訊息接收框 -->
            {% with messages = get_flashed_messages(with_categories=true) %}
                {% if messages %}
                <div style="width: 100%; margin-bottom: 16px;">
                    {% for category, message in messages %}
                        <div class="alert alert-dismissible fade show {{ 'alert-m-danger' if category == 'error' else 'alert-m-success' }}">
                            {{ message }}
                            <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
                        </div>
                    {% endfor %}
                </div>
                {% endif %}
            {% endwith %}

            <div class="page-card">
                <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:16px; padding:24px 24px 0;">
                    <div style="font-size:20px; font-weight:800; color:#4A4036; display: flex; align-items: center; gap: 6px;">
                        AI 通過信件清單
                        <span class="header-badge approved" style="margin-left: 0;">已通過</span>
                    </div>

                    <div class="tab-nav">
                        <a href="{{ url_for('f010_list') }}" class="tab-link is-inactive">待辦案件管理<span class="tab-badge">{{ tab_counts.pending }}</span></a>
                        <span class="tab-link is-active">通過信件清單<span class="tab-badge">{{ tab_counts.approved }}</span></span>
                        <a href="{{ url_for('rejected_list') }}" class="tab-link is-inactive">不通過信件清單<span class="tab-badge">{{ tab_counts.rejected }}</span></a>
                    </div>
                </div>

                <div class="table-wrapper">
                    <table class="custom-table">
                        <colgroup>
                            <col style="width:90px;">
                            <col style="width:90px;">
                            <col style="width:100px;">
                            <col style="width:170px;">
                            <col>
                            <col style="width:100px;">
                        </colgroup>
                        <thead>
                            <tr>
                                <th>問題單號</th>
                                <th>姓名</th>
                                <th>部門</th>
                                <th>時間</th>
                                <th>摘要</th>
                                <th>操作</th>
                            </tr>
                        </thead>
                        <tbody>
                        {% for c in paged_cases %}
                            <tr>
                                <td style="font-weight: 700; color: #729387;">{{ c.id }}</td>
                                <td style="font-weight: 600;">{{ c.employee_name }}</td>
                                <td style="font-weight: 600;">{{ c.employee_department }}</td>
                                <td style="font-size: 14px; color: #8A7F75;">{{ c.time }}</td>
                                <td class="wrap-text" style="font-weight: 600;">{{ c.question_content }}</td>
                                <td>
                                    <a href="{{ url_for('f012', prob_detail_num=c.id, emp_num_r=emp_num_map.get(c.id, '')) }}"
                                        class="btn-action btn-action-view">檢視</a>
                                </td>
                            </tr>
                        {% else %}
                            <tr>
                                <td colspan="6" class="empty-row">目前沒有通過信件資料</td>
                            </tr>
                        {% endfor %}
                        </tbody>
                    </table>
                </div>

                <!-- 分頁頁碼 -->
                {% if total_pages > 1 %}
                <p class="pagination-footer">顯示第 {{ (page - 1) * per_page + 1 }} 至 {{ [page * per_page, total] | min }} 項，共 {{ total }} 項結果</p>
                <ul class="pagination">
                    <li class="page-item {% if page == 1 %}disabled{% endif %}">
                        <a class="page-link" href="?page={{ page - 1 }}">‹</a>
                    </li>
                    {% for p in page_range %}
                        {% if p is none %}
                        <li class="page-item ellipsis"><span class="page-link">…</span></li>
                        {% else %}
                        <li class="page-item {% if p == page %}active{% endif %}">
                            <a class="page-link" href="?page={{ p }}">{{ p }}</a>
                        </li>
                        {% endif %}
                    {% endfor %}
                    <li class="page-item {% if page == total_pages %}disabled{% endif %}">
                        <a class="page-link" href="?page={{ page + 1 }}">›</a>
                    </li>
                </ul>
                {% endif %}
            </div>
        </div>
    </div>
    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/js/bootstrap.bundle.min.js"></script>
    </body>
    </html>
    """

    return render_template_string(
        html,
        paged_cases=paged_cases,
        emp_num_map=emp_num_map,
        page=page,
        total_pages=total_pages,
        total=total,
        base_style=base_style,
        tab_counts=tab_counts,
        page_range=_build_page_range(page, total_pages),
        per_page=per_page
    )


# ==================================================
# F017：不通過信件清單
# ==================================================
@app.route("/rejected")
def rejected_list():
    if "emp_num" not in session:
        return redirect(LARAVEL_HOME_URL)

    current_emp_num = session["emp_num"]
    rejected_cases = []
    emp_num_map = {}

    try:
        conn = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()

        cursor.execute("""
            SELECT
                d.prob_detail_num,
                ISNULL(c.employee_name, '') AS employee_name,
                ISNULL(c.employee_department, '') AS employee_department,
                ISNULL(CONVERT(varchar(19), d.close_datetime, 120), ISNULL(c.create_datetime, '')) AS show_time,
                ISNULL(d.question_content, ISNULL(c.question_content, '')) AS question_content,
                ISNULL(d.emp_num, '') AS responsible_emp_num
            FROM dbo.problem_details_info d
            LEFT JOIN dbo.cases c ON c.id = d.prob_detail_num
            WHERE d.review_status = '2'
              AND d.emp_num = ?
            ORDER BY d.prob_detail_num DESC
        """, (current_emp_num,))

        for row in cursor.fetchall():
            rejected_cases.append({
                "id": row[0],
                "employee_name": row[1] or "",
                "employee_department": row[2] or "",
                "time": row[3] or "",
                "question_content": row[4] or ""
            })
            emp_num_map[row[0]] = row[5] or ""

        cursor.close()
        conn.close()

    except Exception as e:
        return f"讀取不通過信件清單失敗：{e}"

    tab_counts = _get_tab_counts(current_emp_num)

    per_page    = 15
    page        = int(request.args.get("page", 1))
    total       = len(rejected_cases)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page        = max(1, min(page, total_pages))
    paged_cases = rejected_cases[(page - 1) * per_page : page * per_page]

    html = """
    <!DOCTYPE html>
    <html lang="zh-TW">
    <head>
        <meta charset="UTF-8">
        <title>不通過信件清單</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
        {{ base_style|safe }}
    </head>
    <body>
    <div class="page-wrapper">
        <div class="page-shell">

            <!-- 第一行：麵包屑與回首頁按鈕 -->
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; width: 100%;">
                <nav aria-label="breadcrumb" class="breadcrumb-nav" style="margin: 0;">
                    <ol class="breadcrumb-list">
                        <li class="breadcrumb-item"><a href="http://{{ request.host.split(':')[0] }}:8000/home">首頁</a></li>
                        <li class="breadcrumb-separator">/</li>
                        <li class="breadcrumb-item active" aria-current="page">不通過信件清單</li>
                    </ol>
                </nav>
                <a href="http://{{ request.host.split(':')[0] }}:8000/home" class="btn-home">← 回首頁</a>
            </div>

            <!-- 🟢 補上訊息接收框 -->
            {% with messages = get_flashed_messages(with_categories=true) %}
                {% if messages %}
                <div style="width: 100%; margin-bottom: 16px;">
                    {% for category, message in messages %}
                        <div class="alert alert-dismissible fade show {{ 'alert-m-danger' if category == 'error' else 'alert-m-success' }}">
                            {{ message }}
                            <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
                        </div>
                    {% endfor %}
                </div>
                {% endif %}
            {% endwith %}

            <div class="page-card">
                <div style="display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:16px; padding:24px 24px 0;">
                    <div style="font-size:20px; font-weight:800; color:#4A4036; display: flex; align-items: center; gap: 6px;">
                        AI 不通過信件清單
                        <span class="header-badge rejected" style="margin-left: 0;">不通過</span>
                    </div>

                    <div class="tab-nav">
                        <a href="{{ url_for('f010_list') }}" class="tab-link is-inactive">待辦案件管理<span class="tab-badge">{{ tab_counts.pending }}</span></a>
                        <a href="{{ url_for('approved_list') }}" class="tab-link is-inactive">通過信件清單<span class="tab-badge">{{ tab_counts.approved }}</span></a>
                        <span class="tab-link is-active">不通過信件清單<span class="tab-badge">{{ tab_counts.rejected }}</span></span>
                    </div>
                </div>

                <div class="table-wrapper">
                    <table class="custom-table">
                        <colgroup>
                            <col style="width:90px;">
                            <col style="width:90px;">
                            <col style="width:100px;">
                            <col style="width:170px;">
                            <col>
                            <col style="width:100px;">
                        </colgroup>
                        <thead>
                            <tr>
                                <th>問題單號</th>
                                <th>姓名</th>
                                <th>部門</th>
                                <th>時間</th>
                                <th>摘要</th>
                                <th>操作</th>
                            </tr>
                        </thead>
                        <tbody>
                        {% for c in paged_cases %}
                            <tr>
                                <td style="font-weight: 700; color: #729387;">{{ c.id }}</td>
                                <td style="font-weight: 600;">{{ c.employee_name }}</td>
                                <td style="font-weight: 600;">{{ c.employee_department }}</td>
                                <td style="font-size: 14px; color: #8A7F75;">{{ c.time }}</td>
                                <td class="wrap-text" style="font-weight: 600;">{{ c.question_content }}</td>
                                <td>
                                    <a href="{{ url_for('f012', prob_detail_num=c.id, emp_num_r=emp_num_map.get(c.id, '')) }}"
                                        class="btn-action btn-action-view">檢視</a>
                                </td>
                            </tr>
                        {% else %}
                            <tr>
                                <td colspan="6" class="empty-row">目前沒有不通過信件資料</td>
                            </tr>
                        {% endfor %}
                        </tbody>
                    </table>
                </div>

                <!-- 分頁頁碼 -->
                {% if total_pages > 1 %}
                <p class="pagination-footer">顯示第 {{ (page - 1) * per_page + 1 }} 至 {{ [page * per_page, total] | min }} 項，共 {{ total }} 項結果</p>
                <ul class="pagination">
                    <li class="page-item {% if page == 1 %}disabled{% endif %}">
                        <a class="page-link" href="?page={{ page - 1 }}">‹</a>
                    </li>
                    {% for p in page_range %}
                        {% if p is none %}
                        <li class="page-item ellipsis"><span class="page-link">…</span></li>
                        {% else %}
                        <li class="page-item {% if p == page %}active{% endif %}">
                            <a class="page-link" href="?page={{ p }}">{{ p }}</a>
                        </li>
                        {% endif %}
                    {% endfor %}
                    <li class="page-item {% if page == total_pages %}disabled{% endif %}">
                        <a class="page-link" href="?page={{ page + 1 }}">›</a>
                    </li>
                </ul>
                {% endif %}
            </div>
        </div>
    </div>
    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/js/bootstrap.bundle.min.js"></script>
    </body>
    </html>
    """

    return render_template_string(
        html,
        paged_cases=paged_cases,
        emp_num_map=emp_num_map,
        page=page,
        total_pages=total_pages,
        total=total,
        base_style=base_style,
        tab_counts=tab_counts,
        page_range=_build_page_range(page, total_pages),
        per_page=per_page
    )

if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)