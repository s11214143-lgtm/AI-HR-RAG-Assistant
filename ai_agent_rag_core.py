# ==========================================================
# AI x HR 常駐式 AI Agent 與 RAG 檢索生成核心模組
# ==========================================================
import warnings
warnings.filterwarnings("ignore")
import imaplib
import smtplib
import email
import pyodbc
from datetime import datetime
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.header import decode_header

import time
import re

from ollama import chat

import sys
import os

class Logger(object):
    def __init__(self):
        self.terminal = sys.stdout
        log_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../../storage/logs'))
        os.makedirs(log_dir, exist_ok=True)
        self.log_path = os.path.join(log_dir, 'python_core.log')
        self.log = open(self.log_path, "a", encoding="utf-8")

    def write(self, message):
        self.terminal.write(message)
        self.log.write(message)
        self.log.flush()

    def flush(self):
        self.terminal.flush()
        self.log.flush()

sys.stdout = Logger()
sys.stderr = Logger()

# 環境變數設定（自動向上尋找並讀取 .env）
try:
    from dotenv import load_dotenv, find_dotenv
    env_path = find_dotenv(usecwd=True)
    if not env_path:
        env_path = os.path.abspath(os.path.join(os.path.dirname(__file__), '../../../.env'))
    load_dotenv(env_path)
except ImportError:
    pass

GMAIL_USER = os.getenv("MAIL_USERNAME") or os.getenv("GMAIL_USER", "hr-agent@example.com")
GMAIL_APP_PASSWORD = os.getenv("MAIL_PASSWORD") or os.getenv("GMAIL_APP_PASSWORD", "")

IMAP_SERVER = "imap.gmail.com"
SMTP_SERVER = "smtp.gmail.com"

CHECK_INTERVAL = 10
TARGET_MAIL_ADDRESS = GMAIL_USER
MODEL_NAME = "llama3.1"


# ==========================================================
# F001：自動讀取員工提問郵件
# ==========================================================
def f001_read_email() -> dict | None:
    try:
        mail = imaplib.IMAP4_SSL(IMAP_SERVER)
        mail.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        mail.select("inbox")

        status, messages = mail.search(None, 'UNSEEN')
        mail_ids = messages[0].split()
        if not mail_ids:
            mail.logout()
            return None

        latest_id = mail_ids[-1]
        status, msg_data = mail.fetch(latest_id, "(RFC822)")

        for response_part in msg_data:
            if isinstance(response_part, tuple):
                msg = email.message_from_bytes(response_part[1])

                subject, encoding = decode_header(msg["Subject"])[0]
                if isinstance(subject, bytes):
                    subject = subject.decode(encoding if encoding else "utf-8")

                sender = msg.get("From", "")
                if "<" in sender:
                    sender = sender.split("<")[1].replace(">", "")

                body = ""
                if msg.is_multipart():
                    for part in msg.walk():
                        ctype = part.get_content_type()
                        cdispo = str(part.get("Content-Disposition"))
                        if ctype == "text/plain" and "attachment" not in cdispo:
                            body = part.get_payload(decode=True).decode(errors="ignore")
                            break
                    if not body:
                        part = msg.get_payload(0)
                        body = part.get_payload(decode=True).decode(errors="ignore")
                else:
                    body = msg.get_payload(decode=True).decode(errors="ignore")

                mail_data = {
                    "id"       : str(latest_id),
                    "sender"   : sender,
                    "subject"  : subject,
                    "body"     : body,
                    "sent_time": datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                }

                parsed = parse_mail_template(mail_data)
                mail_data["parsed"] = parsed

                # 過濾系統自動寄出的信，避免無限循環
                subject_lower = subject.lower()
                if "[ai-hr]" in subject_lower or "【已受理】" in subject_lower:
                    print(f"  → 略過系統自動信件或回信：{subject}")
                    mail.logout()
                    return None

                print(f"收到郵件：{subject}")
                mail.logout()
                return mail_data

        mail.logout()
        return None

    except Exception as e:
        print(f"郵件讀取失敗: {e}")
        return None


def send_gmail(to_addr, subject, body):
    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"]    = GMAIL_USER
        msg["To"]      = to_addr

        server = smtplib.SMTP_SSL(SMTP_SERVER, 465)
        server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_USER, to_addr, msg.as_string())
        server.quit()

        print(f"  → 郵件已寄送：{to_addr}")

    except Exception as e:
        print(f"郵件寄信失敗: {e}")


# ==========================================================
# SQL Server 資料庫設定
# ==========================================================
DB_CONFIG = {
    'DRIVER'            : '{ODBC Driver 17 for SQL Server}',
    'SERVER'            : os.getenv('DB_HOST', 'localhost'),
    'DATABASE'          : os.getenv('DB_DATABASE', 'AIXHR'),
    'Trusted_Connection': 'yes'
}

DEFAULT_QDC_NUM = 12
DEFAULT_QDC_CONFIG_KEYS = [
    "DEFAULT_QDC_NUM",
    "DEFAULT_COMMON_QDC_NUM",
    "COMMON_QDC_NUM",
    "通用類別",
    "預設通用類別",
]

DB_CONFIG_SA = {
    'DRIVER'  : os.getenv('DB_DRIVER', '{ODBC Driver 17 for SQL Server}'),
    'SERVER'  : os.getenv('DB_HOST') or os.getenv('DB_SERVER', 'localhost'),
    'DATABASE': os.getenv('DB_DATABASE', 'AIXHR'),
    'UID'     : os.getenv('DB_USERNAME') or os.getenv('DB_UID', 'YOUR_DB_USER'),
    'PWD'     : os.getenv('DB_PASSWORD') or os.getenv('DB_PWD', ''),
}

def _get_sa_conn_str() -> str:
    return (
        f"DRIVER={DB_CONFIG_SA['DRIVER']};"
        f"SERVER={DB_CONFIG_SA['SERVER']};"
        f"DATABASE={DB_CONFIG_SA['DATABASE']};"
        f"UID={DB_CONFIG_SA['UID']};"
        f"PWD={DB_CONFIG_SA['PWD']};"
        "TrustServerCertificate=yes;"
    )


def get_default_qdc_num() -> int:
    """從 dbo.system_default_config 讀取預設通用類別，查不到時回傳 DEFAULT_QDC_NUM。"""
    try:
        conn = pyodbc.connect(_get_sa_conn_str())
        cur = conn.cursor()

        cur.execute("""
            SELECT COUNT(*)
            FROM INFORMATION_SCHEMA.TABLES
            WHERE TABLE_SCHEMA = 'dbo'
              AND TABLE_NAME = 'system_default_config'
        """)
        if not cur.fetchone()[0]:
            cur.close()
            conn.close()
            return DEFAULT_QDC_NUM

        cur.execute("""
            SELECT COLUMN_NAME
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = 'dbo'
              AND TABLE_NAME = 'system_default_config'
        """)
        cols = {str(r[0]).lower() for r in cur.fetchall()}
        candidate_sqls = []

        if "qdc_num" in cols:
            if "config_key" in cols:
                placeholders = ",".join("?" for _ in DEFAULT_QDC_CONFIG_KEYS)
                candidate_sqls.append((
                    f"SELECT TOP 1 qdc_num FROM dbo.system_default_config WHERE config_key IN ({placeholders}) ORDER BY 1",
                    DEFAULT_QDC_CONFIG_KEYS
                ))
            if "default_type" in cols:
                placeholders = ",".join("?" for _ in DEFAULT_QDC_CONFIG_KEYS)
                candidate_sqls.append((
                    f"SELECT TOP 1 qdc_num FROM dbo.system_default_config WHERE default_type IN ({placeholders}) ORDER BY 1",
                    DEFAULT_QDC_CONFIG_KEYS
                ))
            candidate_sqls.append((
                "SELECT TOP 1 qdc_num FROM dbo.system_default_config WHERE qdc_num IS NOT NULL ORDER BY 1",
                []
            ))

        key_cols = [c for c in ["config_key", "default_key", "setting_key", "config_name", "default_name"] if c in cols]
        val_cols = [c for c in ["config_value", "default_value", "setting_value", "value"] if c in cols]

        for key_col in key_cols:
            for val_col in val_cols:
                placeholders = ",".join("?" for _ in DEFAULT_QDC_CONFIG_KEYS)
                candidate_sqls.append((
                    f"SELECT TOP 1 {val_col} FROM dbo.system_default_config WHERE {key_col} IN ({placeholders})",
                    DEFAULT_QDC_CONFIG_KEYS
                ))

        for sql, params in candidate_sqls:
            try:
                cur.execute(sql, params)
                row = cur.fetchone()
                if row and row[0] is not None:
                    qdc_num = int(row[0])
                    cur.close()
                    conn.close()
                    return qdc_num
            except Exception:
                continue

        cur.close()
        conn.close()
        return DEFAULT_QDC_NUM
    except Exception:
        return DEFAULT_QDC_NUM


def parse_mail_template(mail_data: dict) -> dict:
    body    = mail_data.get("body", "")
    subject = mail_data.get("subject", "")

    is_inquiry = (
        "員工提問事項" in subject
        or "我想請問" in body
        or any(kw in subject for kw in ["請問", "問題", "故障", "無法", "異常", "申請", "協助"])
    )

    match = re.search(r'您好[，,]\s*我想請問\s*(.*)', body, re.DOTALL)
    if match:
        content      = match.group(1).strip()
        sender_match = re.search(r'[（(]([^）)]+)[）)]\s*$', content)
        if sender_match:
            sender_info = sender_match.group(1).strip()
            question    = content[:sender_match.start()].strip()
        else:
            question    = content
            sender_info = ""
    else:
        question    = body.strip()
        sender_info = ""

    return {
        "email"      : mail_data.get("sender", ""),
        "subject"    : subject,
        "is_inquiry" : is_inquiry,
        "question"   : question,
        "sender_info": sender_info,
        "sent_time"  : mail_data.get("sent_time", ""),
        "raw_body"   : body,
    }


# ==========================================================
# F002：取得員工基本資料
# ==========================================================
def f002_get_emp_data(email_addr: str) -> tuple:
    try:
        conn_str = (
            f"DRIVER={DB_CONFIG['DRIVER']};"
            f"SERVER={DB_CONFIG['SERVER']};"
            f"DATABASE={DB_CONFIG['DATABASE']};"
            f"Trusted_Connection={DB_CONFIG['Trusted_Connection']};"
        )
        conn   = pyodbc.connect(conn_str)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT e.emp_num AS emp_num_q, e.dep_num AS department_num, e.emp_email
            FROM dbo.Employees e
            WHERE e.emp_email = ?
        """, (email_addr,))

        row = cursor.fetchone()
        cursor.close()
        conn.close()
        if row:
            return row.emp_num_q, row.department_num
        return "UNKNOWN", "UNKNOWN"
    except Exception:
        return "UNKNOWN", "UNKNOWN"


# ==========================================================
# F003 & F003-1：關鍵字查詢、自動寫入待審核與三層路由分析
# ==========================================================
def find_qdc_by_keywords(keywords: list):
    if not keywords:
        return None
    conn = pyodbc.connect(_get_sa_conn_str())
    cur  = conn.cursor()
    try:
        for kw in keywords:
            kw = str(kw).strip()
            if not kw:
                continue
            cur.execute("""
                SELECT TOP 1 qdc_num
                FROM dbo.problem_keyword_info
                WHERE keyword = ? AND keyword_status = '1'
            """, kw)
            row = cur.fetchone()
            if row:
                return row[0]
        return None
    finally:
        cur.close()
        conn.close()


def insert_pending_keyword(keyword: str):
    """新關鍵字查無紀錄時自動寫入待審核狀態 (keyword_status='0')。"""
    keyword = str(keyword).strip()
    if not keyword:
        return get_default_qdc_num()

    conn = pyodbc.connect(_get_sa_conn_str())
    cur  = conn.cursor()
    try:
        cur.execute("""
            SELECT TOP 1 qdc_num, keyword_status
            FROM dbo.problem_keyword_info
            WHERE keyword = ?
        """, keyword)
        row = cur.fetchone()
        if row:
            return row[0]

        default_qdc = get_default_qdc_num()
        cur.execute("""
            INSERT INTO dbo.problem_keyword_info (qdc_num, keyword, keyword_status)
            VALUES (?, ?, '0')
        """, default_qdc, keyword)
        conn.commit()
        return default_qdc
    finally:
        cur.close()
        conn.close()


def save_new_keywords_from_issues(keywords: list):
    if not keywords:
        return
    for kw in keywords:
        kw = str(kw).strip()
        if kw:
            insert_pending_keyword(kw)


def extract_issues_only(text: str) -> dict:
    """從地端 LLM 輸出中解析多問題 JSON 陣列（含非標準格式容錯處理）。"""
    import json as _json
    text = text.strip()
    if "__END_JSON__" in text:
        text = text[:text.index("__END_JSON__")].strip()

    all_issues = []
    try:
        obj = _json.loads(text)
        if "issues" in obj:
            return {"issues": obj["issues"]}
    except Exception:
        pass

    pos = 0
    while True:
        m = re.search(r'"issues"\s*:\s*\[', text[pos:])
        if not m:
            break
        start     = pos + m.end() - 1
        depth     = 0
        in_string = False
        escape    = False
        found     = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                continue
            else:
                if ch == '"':
                    in_string = True
                    continue
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    array_text = text[start:i+1]
                    try:
                        issues = _json.loads(array_text)
                        if isinstance(issues, list):
                            all_issues.extend(issues)
                    except Exception:
                        pass
                    pos   = i + 1
                    found = True
                    break
        if not found:
            break

    if all_issues:
        return {"issues": all_issues}

    for m in re.finditer(r'\{[^{}]*\}', text, re.DOTALL):
        try:
            obj = _json.loads(m.group())
            if "issues" in obj:
                all_issues.extend(obj["issues"])
        except Exception:
            pass

    return {"issues": all_issues}


def get_dynamic_categories():
    try:
        conn = pyodbc.connect(_get_sa_conn_str())
        cur = conn.cursor()
        cur.execute("SELECT qdc_num, qdc_name FROM dbo.Question_Doc_Category ORDER BY qdc_num")
        rows = cur.fetchall()
        cur.close()
        conn.close()

        if not rows:
            return "12: 通用類別 (預設)", ["12"]

        cat_text_list = [f"{row.qdc_num}: {row.qdc_name}" for row in rows]
        valid_nums = [str(row.qdc_num) for row in rows]
        if "12" not in valid_nums:
            valid_nums.append("12")

        return "\n".join(cat_text_list), valid_nums
    except Exception:
        return "12: 通用類別", ["12"]


def f003_ai_multi_issues(parsed: dict) -> dict:
    """F003: 動態 Prompt 多問題拆解 + 三層防護路由（資料庫精準命中 -> AI 語意推測 -> 退回通用類別）。"""
    email_content = parsed.get("question", parsed.get("raw_body", ""))
    categories_text, valid_categories = get_dynamic_categories()

    user_msg = (
        "你是企業郵件問題分析助手。你只能輸出合法 JSON，禁止輸出任何多餘文字。輸出完畢後加上 __END_JSON__。\n\n"
        "如果郵件中包含兩個以上不同主題的問題，必須拆分成多筆 issues。\n\n"
        "【問題類別對照表】（請依據上下文判斷最適合的 qdc_num 數字）：\n"
        f"{categories_text}\n\n"
        "【關鍵字萃取規則】：\n"
        "1. 請只抓取與 HR 領域高度相關的「專有名詞」或「具體事項」（例如：育嬰留停、特休、加班費、職災）。\n"
        "2. 絕對禁止抓取廣泛的動詞或毫無鑑別度的詞彙（禁止抓取：申請、問題、辦法、如何、請問、怎麼算）。\n"
        "3. 關鍵字最多輸出 3 個即可，寧缺勿濫。\n\n"
        '輸出格式：\n{\n  "issues": [\n    {\n      "question_content": "...",\n      "keywords": ["...", "..."],\n      "qdc_num": 12\n    }\n  ]\n}\n\n'
        f"郵件內容：\n{email_content}\n__END_JSON__"
    )

    resp = chat(
        model=MODEL_NAME,
        messages=[{"role": "user", "content": user_msg}],
        options={"temperature": 0.1, "num_predict": 512},
        stream=False
    )

    raw = resp["message"]["content"].strip()
    data = extract_issues_only(raw)
    issues = data.get("issues", [])
    fixed = []

    for it in issues if isinstance(issues, list) else []:
        if not isinstance(it, dict):
            continue

        summary = str(it.get("question_content", "")).strip()
        kws = [str(k).strip() for k in (it.get("keywords", []) or []) if str(k).strip()][:3]
        if not kws:
            kws = ["未分類問題"]

        save_new_keywords_from_issues(kws)

        # 第一層：資料庫精準命中
        db_qdc = find_qdc_by_keywords(kws)
        if db_qdc is not None:
            qdc_num = db_qdc
            match_status = "db_matched"
        else:
            llm_qdc = it.get("qdc_num")
            # 第二層：AI 語意推測
            if llm_qdc and str(llm_qdc) in valid_categories:
                qdc_num = str(llm_qdc)
                match_status = "ai_matched"
            else:
                # 第三層：退回通用類別
                qdc_num = get_default_qdc_num()
                match_status = "default"

        fixed.append({
            "question_content": summary,
            "keywords"        : kws,
            "qdc_num"         : qdc_num,
            "match_status"    : match_status
        })

    first = fixed[0] if fixed else {
        "question_content": "",
        "keywords"        : ["未分類問題"],
        "qdc_num"         : get_default_qdc_num(),
        "match_status"    : "default"
    }

    return {
        "summary"     : first["question_content"],
        "keywords"    : first["keywords"],
        "qdc_num"     : first["qdc_num"],
        "match_status": first["match_status"],
        "email"       : parsed.get("email", ""),
        "sent_time"   : parsed.get("sent_time", ""),
        "question"    : email_content,
        "issues"      : fixed,
    }


def f004_category_detection(issue: dict) -> list[str]:
    qdc_num = issue.get("qdc_num") or get_default_qdc_num()
    return [str(qdc_num)]


CATEGORY_LABEL = {
    "4"  : "薪資相關",
    "5"  : "薪資福利相關",
    "10" : "假勤管理相關",
    "6"  : "員工發展相關",
    "7"  : "法律合規相關",
    "8"  : "人事行政相關",
    "9"  : "設施資源相關",
    "11" : "勞安衛管理相關",
    "UNKNOWN": "無法分類（需人工處理）",
}


# ==========================================================
# F005 & F006：負責人查詢與主從資料表寫入
# ==========================================================
def f005_get_responsible_emp(qdc_num: str, silent: bool = False) -> tuple:
    try:
        conn   = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()
        cursor.execute("SELECT TOP 1 emp_num FROM dbo.Question_Doc_Category WHERE qdc_num = ?", (qdc_num,))
        row = cursor.fetchone()
        if not row:
            cursor.close()
            conn.close()
            return "UNKNOWN", "UNKNOWN"

        responsible_emp_num = row.emp_num
        cursor.execute("SELECT dep_num FROM dbo.Employees WHERE emp_num = ?", (responsible_emp_num,))
        row2 = cursor.fetchone()
        cursor.close()
        conn.close()

        return (responsible_emp_num, row2.dep_num) if row2 else (responsible_emp_num, "UNKNOWN")
    except Exception:
        return "UNKNOWN", "UNKNOWN"


def f006a_insert_main(mail_data: dict, emp_num_q: str) -> str:
    try:
        original_mail = mail_data.get("body", "")
        def to_int_or_none(val):
            try:
                return int(val)
            except (TypeError, ValueError):
                return None

        conn   = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO dbo.problem_management_info (emp_num_q, original_mail, is_replied, send_datetime)
            OUTPUT INSERTED.prob_num
            VALUES (?, ?, '0', GETDATE())
        """, (to_int_or_none(emp_num_q), original_mail))

        row      = cursor.fetchone()
        prob_num = row[0] if row else None
        if not prob_num:
            conn.rollback()
            cursor.close()
            conn.close()
            return "UNKNOWN"

        conn.commit()
        cursor.close()
        conn.close()
        return str(prob_num)
    except Exception:
        return "UNKNOWN"


def f006b_insert_detail(prob_num: str, qdc_num: str, analysis: dict,
                        emp_num_q: str, responsible_emp_num: str, responsible_dep_num: str) -> str:
    try:
        question_content = analysis.get("summary", "")
        question_summary = question_content[:255]
        raw_keywords     = analysis.get("keywords", [])
        keywords_str     = (", ".join(str(k) for k in raw_keywords) if isinstance(raw_keywords, list) else str(raw_keywords))[:500]

        def to_int_or_none(val):
            try:
                return int(val)
            except (TypeError, ValueError):
                return None

        conn   = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO dbo.problem_details_info (
                prob_num, question_content, question_summary, qdc_num, emp_num, dep_num,
                answer_content, answer_status, review_status, reply_datetime, keyword_num, keywords
            )
            OUTPUT INSERTED.prob_detail_num
            VALUES (?, ?, ?, ?, ?, ?, NULL, '0', '0', NULL, NULL, ?)
        """, (
            to_int_or_none(prob_num), question_content, question_summary,
            to_int_or_none(qdc_num), to_int_or_none(responsible_emp_num),
            to_int_or_none(responsible_dep_num), keywords_str if keywords_str else None,
        ))

        row2            = cursor.fetchone()
        prob_detail_num = str(row2[0]) if row2 else "UNKNOWN"
        conn.commit()
        cursor.close()
        conn.close()
        return prob_detail_num
    except Exception:
        return "UNKNOWN"


# ==========================================================
# F007：RAG 知識庫檢索與地端 Llama 3.1 回覆生成
# ==========================================================
def f007_ai_generate_answer(summary: str, keywords: list, qdc_num: str = "") -> dict:
    if not summary or not summary.strip():
        return {
            "answer"            : "問題內容為空，無法生成回覆。",
            "referenced_doc_ids": [],
            "status"            : "fail"
        }
    try:
        from langchain_chroma import Chroma
        from langchain_ollama import OllamaEmbeddings, OllamaLLM
        from langchain_core.prompts import PromptTemplate
        from langchain_core.output_parsers import StrOutputParser
        import chromadb

        embeddings = OllamaEmbeddings(model="nomic-embed-text")
        chromadb.api.client.SharedSystemClient.clear_system_cache()

        vec_dir   = os.getenv("VECTOR_DB_DIR", os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../vector_db")))
        vector_db = Chroma(persist_directory=vec_dir, embedding_function=embeddings)
        llm       = OllamaLLM(model=MODEL_NAME, temperature=0, num_predict=1024)

        keywords_str = " ".join(keywords) if isinstance(keywords, list) else str(keywords)
        query        = f"{summary} {keywords_str}".strip()

        # 依問題類別 (qdc_num) 過濾檢索範圍，無命中再退回全庫搜尋
        relevant_docs = []
        if qdc_num and qdc_num not in ("", "UNKNOWN"):
            for qdc_val in (int(qdc_num), str(qdc_num)):
                try:
                    retriever     = vector_db.as_retriever(search_kwargs={"k": 3, "filter": {"qdc_num": qdc_val}})
                    relevant_docs = retriever.invoke(query)
                    if relevant_docs:
                        break
                except Exception:
                    relevant_docs = []

            if not relevant_docs:
                retriever     = vector_db.as_retriever(search_kwargs={"k": 3})
                relevant_docs = retriever.invoke(query)
        else:
            retriever     = vector_db.as_retriever(search_kwargs={"k": 3})
            relevant_docs = retriever.invoke(query)

        if not relevant_docs:
            return {
                "answer"            : "很抱歉，資料庫中目前查無此項規章，已為您記錄並轉交專人處理。",
                "referenced_doc_ids": [],
                "status"            : "fail"
            }

        context = "\n\n".join([doc.page_content for doc in relevant_docs])

        # 釋放 ChromaDB 佔用資源，避免後續向量庫重建時發生檔案鎖定
        try:
            del retriever
            del vector_db
            import gc
            gc.collect()
        except Exception:
            pass

        prompt_template = (
            "你是台灣公司的 HR 助理，請嚴格執行以下過濾任務：\n\n"
            "1. 請先比對【問題】與【參考資料】的關聯性。\n"
            "2. 若參考資料與問題「毫不相干」或「找不到明確答案」，請【只能】輸出這四個字：【查無資料】\n"
            "3. 若參考資料中確實有答案，請直接回答重點（150字內），絕對不准加上「情況A」、「根據資料」等前言贅字。\n\n"
            "參考資料：\n{context}\n\n"
            "問題：{question}\n\n"
            "回答："
        )
        prompt      = PromptTemplate.from_template(prompt_template)
        chain       = prompt | llm | StrOutputParser()
        answer_text = chain.invoke({"context": context, "question": summary})

        # 整理引用來源文件與 FAQ 編號
        referenced_docs = []
        for doc in relevant_docs:
            source_file = doc.metadata.get("source", "未知來源")
            doc_type    = doc.metadata.get("type")

            if doc_type == "faq":
                fid = doc.metadata.get("faq_id", "未知ID")
                doc_id = f"FAQ_{fid}"
            else:
                page = doc.metadata.get("page")
                base_name = os.path.splitext(source_file)[0]
                doc_id = f"DOC_{base_name}_第{int(page) + 1}頁" if page is not None else f"DOC_{base_name}"

            referenced_docs.append({"file": source_file, "doc_id": doc_id})

        status = "success" if referenced_docs else "fail"
        if status == "fail":
            answer_text = "很抱歉，資料庫中目前查無此項規章，已為您記錄並轉交專人處理。"

        return {
            "answer"            : answer_text,
            "referenced_doc_ids": referenced_docs,
            "status"            : status
        }

    except Exception as e:
        print(f"  → F007 生成失敗：{str(e)[:80]}")
        return {
            "answer"            : "AI 暫時無法生成回覆，系統已將此問題轉交專人處理。",
            "referenced_doc_ids": [],
            "status"            : "fail"
        }


# ==========================================================
# F008：答案狀態判定、拒答防呆攔截與資料庫同步更新
# ==========================================================
def _is_no_data_answer(answer_text: str) -> bool:
    """攔截模型變形的「查無資料 / 無法回答」輸出，強制轉交人工處理。"""
    if not answer_text:
        return True
    text = answer_text.replace(" ", "").replace("\n", "")
    fail_keywords = ["查無資料", "沒有相關補助", "沒有相關資訊", "未提及", "並無相關"]
    return any(kw in text for kw in fail_keywords)


def f008_status_check(prob_num: str, ai_result: dict, qdc_num: str,
                      emp_num_q: str, responsible_emp_num: str) -> str:
    if "UNKNOWN" in (qdc_num, emp_num_q, responsible_emp_num):
        return "失敗"

    answer_content = ai_result.get("answer", "")
    raw_status     = '1' if ai_result.get("status") == "success" else '0'

    # 若生成內容命中拒答特徵，強制標記為失敗 (answer_status='0')
    db_status = '0' if (raw_status == '1' and _is_no_data_answer(answer_content)) else raw_status

    raw_refs = ai_result.get("referenced_doc_ids", [])
    ref_docs_str = ", ".join(r.get("doc_id", "") for r in raw_refs if r.get("doc_id"))[:1000] if raw_refs else None

    try:
        conn   = pyodbc.connect(_get_sa_conn_str())
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE dbo.problem_details_info
            SET answer_content = ?,
                answer_status  = ?,
                reply_datetime = GETDATE(),
                ref_docs       = ?
            WHERE prob_detail_num = ?
        """, (answer_content, db_status, ref_docs_str, prob_num))
        conn.commit()
        cursor.close()
        conn.close()
    except Exception:
        return "失敗"

    return "成功" if db_status == '1' else "失敗"


# ==========================================================
# F011 & F022：審核與無法生成通知分流
# ==========================================================
def f011_get_pending_processes(prob_detail_num: str) -> list:
    try:
        with pyodbc.connect(_get_sa_conn_str()) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT pd.prob_detail_num, e.emp_email, e.emp_name
                FROM dbo.problem_details_info pd
                JOIN dbo.Employees e ON pd.emp_num = e.emp_num
                WHERE pd.prob_detail_num = ? AND pd.review_status = '0';
            """, (prob_detail_num,))
            return [{"process_id": r[0], "email": r[1], "emp_name": r[2]} for r in cursor.fetchall()]
    except Exception:
        return []


def f011_send_approval_notice(prob_num: str, to_addr: str, qdc_num: str = ""):
    pending_processes = f011_get_pending_processes(prob_num)
    if not pending_processes:
        category_label = CATEGORY_LABEL.get(str(qdc_num), f"類別 {qdc_num}")
        send_gmail(
            to_addr,
            f"【已受理】問題單 {prob_num}",
            f"您好，您的問題單 {prob_num} 已受理。\n問題類別：{category_label}\n將由 HR 負責人協助處理，請稍候。"
        )
    else:
        for item in pending_processes:
            subject = "【問題通知】您有一個新的問題需要處理"
            body = (
                f"親愛的 {item['emp_name']} 您好：\n\n"
                f"您有一個問題需要審核處理，請儘速登入 HR 問題管理系統進行處理與回覆。\n\n"
                f"編號： {item['process_id']}\n"
            )
            send_gmail(item["email"], subject, body)


def f022_send_no_answer_notice(prob_detail_num: str, responsible_emp_num: str) -> None:
    from F100 import F100
    from datetime import datetime as _dt

    DEFAULT_HR_EMAIL = os.getenv("DEFAULT_HR_EMAIL", "hr-admin@example.com")
    DEFAULT_HR_NAME  = "HR 預設負責人"
    APP_URL          = os.getenv("APP_URL", "http://localhost:8000")

    emp_name  = DEFAULT_HR_NAME
    emp_email = DEFAULT_HR_EMAIL

    if responsible_emp_num and responsible_emp_num != "UNKNOWN":
        try:
            conn   = pyodbc.connect(_get_sa_conn_str())
            cursor = conn.cursor()
            cursor.execute("SELECT emp_name, emp_email FROM dbo.Employees WHERE emp_num = ?", (int(responsible_emp_num),))
            row = cursor.fetchone()
            cursor.close()
            conn.close()
            if row:
                emp_name  = row.emp_name  or DEFAULT_HR_NAME
                emp_email = row.emp_email or DEFAULT_HR_EMAIL
        except Exception:
            pass

    F100.send("NO_ANSWER", {
        "email"    : emp_email,
        "emp_name" : emp_name,
        "issue_id" : prob_detail_num,
        "date"     : _dt.now().strftime("%Y年%m月%d日"),
        "app_url"  : APP_URL
    })


# ==========================================================
# F000：系統核心常駐監控主迴圈
# ==========================================================
def f000_core_controller():
    print("F000 系統核心控制啟動 (常駐監控)...")
    while True:
        mail_data = f001_read_email()
        if mail_data:
            parsed = mail_data.get("parsed", {})
            if not parsed.get("is_inquiry", True):
                time.sleep(CHECK_INTERVAL)
                continue

            emp_num_q, _ = f002_get_emp_data(parsed.get("email", mail_data['sender']))
            analysis     = f003_ai_multi_issues(parsed)
            issues       = analysis.get("issues") or [{"question_content": analysis.get("summary", ""), "keywords": analysis.get("keywords", [])}]
            sender_email = parsed.get("email", mail_data['sender'])
            valid_issues = [iss for iss in issues if iss.get("question_content", "").strip()]

            prob_num = f006a_insert_main(mail_data=mail_data, emp_num_q=emp_num_q)

            for issue in valid_issues:
                qdc_num_list = f004_category_detection(issue)
                qdc = qdc_num_list[0]
                if str(qdc) == "UNKNOWN":
                    qdc_num, responsible_emp_num, responsible_dep_num = "UNKNOWN", "UNKNOWN", "UNKNOWN"
                else:
                    emp, dep = f005_get_responsible_emp(qdc, silent=True)
                    qdc_num, responsible_emp_num, responsible_dep_num = qdc, emp, dep

                prob_detail_num = f006b_insert_detail(
                    prob_num=prob_num,
                    qdc_num=qdc_num,
                    analysis={"summary": issue.get("question_content", ""), "keywords": issue.get("keywords", [])},
                    emp_num_q=emp_num_q,
                    responsible_emp_num=responsible_emp_num,
                    responsible_dep_num=responsible_dep_num,
                )

                ai_result = f007_ai_generate_answer(
                    summary=issue.get("question_content", ""),
                    keywords=issue.get("keywords", []),
                    qdc_num=qdc_num
                ) or {"answer": "AI 生成失敗，已轉交人工處理。", "referenced_doc_ids": [], "status": "fail"}

                status = f008_status_check(
                    prob_num=prob_detail_num,
                    ai_result=ai_result,
                    qdc_num=qdc_num,
                    emp_num_q=emp_num_q,
                    responsible_emp_num=responsible_emp_num
                )

                if status == "成功":
                    f011_send_approval_notice(prob_detail_num, sender_email, qdc_num)
                else:
                    f022_send_no_answer_notice(prob_detail_num, responsible_emp_num)

        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    try:
        f000_core_controller()
    except KeyboardInterrupt:
        print("系統已手動停止運作。")