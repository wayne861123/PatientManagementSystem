#! .venv/bin/python3
"""
醫師門診管理系統 - Flask 主程式
管理病患資料、用藥記錄、檢查項目等
"""

from flask import Flask, render_template, request, redirect, url_for, request as flask_request, send_file, Response
from database import init_db, get_connection, validate_required_fields, safe_date, safe_int, log_db_action, logger
from functools import wraps
from datetime import datetime, timedelta
import os
import sys
import uuid
import sqlite3
import time

# Windows 預設 console 編碼為 cp1252，無法輸出中文，
# 此處強制以 UTF-8 輸出以避免 UnicodeEncodeError。
for _stream_name in ("stdout", "stderr"):
    _stream = getattr(sys, _stream_name, None)
    if _stream is not None:
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

import paths
import backup
import version
import updater

# 初始化 Flask 應用
app = Flask(__name__)
app.jinja_env.add_extension('jinja2.ext.loopcontrols')

# 確保使用者資料夾存在
paths.ensure_data_dirs()

# 初始化資料庫
init_db()

# 啟動時保護使用者資料：
#   1. 檢查資料庫完整性，損毀則自動從最新備份還原
#   2. 若今天尚未備份，補建立一份
def _startup_data_protection():
    """啟動時的資料保護作業"""
    try:
        recovery = backup.auto_recover_if_corrupt()
        if recovery['recovered']:
            logger.warning(f"資料庫已自動還原: {recovery['message']}")
            print(f"[ warning ] {recovery['message']}")
        elif not recovery['message'].startswith('資料庫正常'):
            logger.error(f"資料庫完整性異常: {recovery['message']}")
            print(f"[ error ] {recovery['message']}")

        created = backup.ensure_daily_backup()
        if created:
            logger.info(f"已建立每日備份: {created}")
    except Exception as e:  # 保護機制本身不應阻擋程式啟動
        logger.error(f"啟動資料保護作業失敗: {e}")


_startup_data_protection()


# ===========================================================================
# 頁面路由 - 首頁與管理
# ===========================================================================

@app.route("/")
def home():
    """首頁 - 列出所有醫師"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM doctors ORDER BY id")
    doctors = cursor.fetchall()
    
    # 取得即將到期的回診提醒（3天內）
    today = datetime.now().strftime("%Y-%m-%d")
    three_days_later = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")
    
    # 查詢所有病患的最新一筆記錄（先合併兩表，再取最新）
    # 注意：name 欄位現在儲存的是 medicine_id，需要 JOIN 取得實際名稱
    cursor.execute("""
        SELECT 
            patient_id,
            COALESCE(t.name, b.name) as medicine_id,
            COALESCE(t.name, b.name) as medicine_name,
            followup_date,
            next_followup_date,
            all_records.type,
            remain_dose
        FROM (
            SELECT 
                patient_id,
                name,
                followup_date,
                next_followup_date,
                'traditional' as type,
                NULL as remain_dose
            FROM traditional_medicine_record
            UNION ALL
            SELECT 
                patient_id,
                name,
                followup_date,
                next_followup_date,
                'biological' as type,
                remain_dose
            FROM biological_medicine_record
        ) all_records
        LEFT JOIN traditional_medicines t ON all_records.type = 'traditional' AND all_records.name = t.id
        LEFT JOIN biological_medicines b ON all_records.type = 'biological' AND all_records.name = b.id
        ORDER BY followup_date DESC
    """)
    latest_records = cursor.fetchall()
    
    # 建立提醒資料（按病患分組，只取每個病患的第一筆記錄）
    patient_reminders = {}  # {patient_id: {patient_name, doctor_name, reminder_items, urgent_level}}
    processed_patients = set()  # 追蹤已處理的病患
    
    for record in latest_records:
        record_dict = dict(record)
        patient_id = record_dict['patient_id']
        
        # 跳過已處理過的病患（確保只取最新一筆記錄）
        if patient_id in processed_patients:
            continue
        processed_patients.add(patient_id)
        
        # 取得病患和醫師資訊
        cursor.execute("""
            SELECT p.name as patient_name, p.medical_record_number, p.status, d.name as doctor_name
            FROM patients p
            JOIN doctors d ON p.doctor_id = d.id
            WHERE p.id = ?
        """, (patient_id,))
        patient_info = cursor.fetchone()
        if patient_info:
            if patient_info["status"] in ("下車", "隱藏"):
                continue
            patient_reminders[patient_id] = {
                'patient_id': patient_id,
                'patient_name': patient_info['patient_name'],
                'medical_record_number': patient_info['medical_record_number'],
                'status': patient_info['status'],
                'doctor_name': patient_info['doctor_name'],
                'medicine_name': record_dict['medicine_name'],
                'medicine_type': '傳統用藥' if record_dict['type'] == 'traditional' else '生物製劑',
                'reminder_items': [],
                'urgent_level': 'yellow'
            }
        
        # 計算距離下次回診的天數
        days_left = (datetime.strptime(record_dict['next_followup_date'], '%Y-%m-%d') - datetime.now()).days if record_dict['next_followup_date'] else None
        
        # 檢查是否需要回診提醒（3天內）- 每病患只會有一個回診提醒
        if days_left is not None and days_left <= 3:
            patient_reminders[patient_id]['reminder_items'].append({
                'reminder_type': 'followup',
                'days_left': days_left,
                'next_followup_date': record_dict['next_followup_date']
            })
        
        # 檢查是否需要生物製劑針數不足提醒（<= 1 針）
        if record_dict['type'] == 'biological' and record_dict['remain_dose'] is not None and record_dict['remain_dose'] <= 1:
            patient_reminders[patient_id]['reminder_items'].append({
                'reminder_type': 'dose',
                'remain_dose': record_dict['remain_dose'],
                'medicine_name': record_dict['medicine_name']
            })
    
    # 計算緊急程度並排序
    reminders = []
    for patient_id, data in patient_reminders.items():
        # 如果沒有任何提醒項目，跳過
        if not data['reminder_items']:
            continue
            
        # 計算緊急程度
        max_urgent = 'yellow'
        for item in data['reminder_items']:
            # 回診 <= 1 天為紅燈
            if item['reminder_type'] == 'followup' and item['days_left'] <= 1:
                max_urgent = 'red'
                break
            # 針數為 0 為紅燈
            if item['reminder_type'] == 'dose' and item['remain_dose'] == 0:
                max_urgent = 'red'
                break
        
        data['urgent_level'] = max_urgent
        reminders.append(data)
    
    # 按緊急程度排序（紅燈優先）
    reminders.sort(key=lambda x: (0 if x['urgent_level'] == 'red' else 1))
    
    # 取得待辦事項
    cursor.execute("SELECT * FROM todos ORDER BY is_done ASC, id DESC")
    todos = cursor.fetchall()
    
    conn.close()
    return render_template("home.html", doctors=doctors, reminders=reminders, todos=todos)


@app.route("/management/doctors")
def management_doctors():
    """醫師管理頁面"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM doctors ORDER BY id")
    doctors = cursor.fetchall()
    conn.close()
    return render_template("management.html", type="doctors", items=doctors)


@app.route("/management/diseases")
def management_diseases():
    """疾病管理頁面"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM diseases ORDER BY id")
    diseases = cursor.fetchall()
    conn.close()
    return render_template("management.html", type="diseases", items=diseases)


@app.route("/management/examinations")
def management_examinations():
    """檢查項目管理頁面"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM examinations ORDER BY id")
    examinations = cursor.fetchall()
    conn.close()
    return render_template("management.html", type="examinations", items=examinations)


@app.route("/management/medicines")
def management_medicines():
    """藥物管理頁面"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM traditional_medicines ORDER BY id")
    traditional_medicines = cursor.fetchall()
    cursor.execute("SELECT * FROM biological_medicines ORDER BY id")
    biological_medicines = cursor.fetchall()
    cursor.execute("SELECT * FROM additional_medicines ORDER BY id")
    additional_medicines = cursor.fetchall()
    conn.close()
    return render_template("management.html", type="medicines", items=traditional_medicines + biological_medicines, additional_medicines=additional_medicines)


@app.route("/pasi")
def pasi_score():
    """PASI分數試算頁面"""
    return render_template("pasi_score.html")


# ===========================================================================
# 病患列表共用 - 目前用藥查詢與關鍵字搜尋
# ===========================================================================

def get_current_medicines(cursor):
    """取得每位病患「目前正在使用」的藥物（與 patient_detail 的判定一致）。

    規則：traditional / biological 兩張用藥記錄表各取該病患 id 最大的一筆，
    再以 followup_date 較新者為目前用藥（相同時採生物製劑）。
    記錄的 name 欄位儲存藥物目錄 ID（TEXT），JOIN 目錄取實際名稱；
    對照不到時退回儲存值（相容舊資料 name 直接存藥名的列）。

    回傳 dict：{patient_id: {"name": 藥名, "additional_medicine": 額外藥物字串}}
    沒有任何用藥記錄的病患不會出現在結果中。
    """
    cursor.execute("""
        SELECT patient_id, medicine_name, additional_medicine
        FROM (
            SELECT per_patient.patient_id,
                   COALESCE(tm.name, bm.name, per_patient.name) AS medicine_name,
                   per_patient.additional_medicine,
                   ROW_NUMBER() OVER (
                       PARTITION BY per_patient.patient_id
                       ORDER BY per_patient.followup_date DESC,
                                CASE per_patient.type WHEN 'biological' THEN 1 ELSE 0 END DESC
                   ) AS rn
            FROM (
                SELECT patient_id, name, additional_medicine, followup_date, 'traditional' AS type
                FROM (
                    SELECT patient_id, name, additional_medicine, followup_date,
                           ROW_NUMBER() OVER (PARTITION BY patient_id ORDER BY id DESC) AS rn
                    FROM traditional_medicine_record
                ) WHERE rn = 1
                UNION ALL
                SELECT patient_id, name, additional_medicine, followup_date, 'biological' AS type
                FROM (
                    SELECT patient_id, name, additional_medicine, followup_date,
                           ROW_NUMBER() OVER (PARTITION BY patient_id ORDER BY id DESC) AS rn
                    FROM biological_medicine_record
                ) WHERE rn = 1
            ) per_patient
            LEFT JOIN traditional_medicines tm
                   ON per_patient.type = 'traditional' AND per_patient.name = tm.id
            LEFT JOIN biological_medicines bm
                   ON per_patient.type = 'biological' AND per_patient.name = bm.id
        )
        WHERE rn = 1
    """)
    return {
        row["patient_id"]: {
            "name": row["medicine_name"] or "",
            "additional_medicine": row["additional_medicine"] or "",
        }
        for row in cursor.fetchall()
    }


def keyword_condition(search_keyword, current_medicines):
    """產生關鍵字搜尋 SQL 片段（呼叫端的查詢必須以 p 作為 patients 的別名）。

    比對：姓名、病歷號、身分證號（SQL LIKE）＋ 目前使用藥物
    （Python 端不分大小寫子字串比對，命中後以參數化 p.id IN (...) 注入）。

    回傳 (fragment, params)：fragment 形如 " AND (...)"，可直接串接在查詢字串後。
    """
    pattern = f"%{search_keyword}%"
    fragment = " AND (p.name LIKE ? OR p.medical_record_number LIKE ? OR p.id_number LIKE ?"
    params = [pattern, pattern, pattern]

    keyword = search_keyword.lower()
    matched_ids = [
        patient_id
        for patient_id, med in current_medicines.items()
        if keyword in (med["name"] + "," + med["additional_medicine"]).lower()
    ]
    if matched_ids:
        placeholders = ", ".join("?" for _ in matched_ids)
        fragment += f" OR p.id IN ({placeholders})"
        params.extend(matched_ids)
    fragment += ")"
    return fragment, params


@app.route("/all-patients")
def all_patients():
    """所有病患列表頁面 - 含篩選功能"""
    conn = get_connection()
    cursor = conn.cursor()
    
    # 取得所有醫師（用於篩選下拉選單）
    cursor.execute("SELECT * FROM doctors WHERE disable IS NULL OR disable = 0 ORDER BY id")
    doctors = cursor.fetchall()
    
    # 取得所有疾病（用於篩選下拉選單）
    cursor.execute("SELECT * FROM diseases WHERE disable IS NULL OR disable = 0 ORDER BY id")
    diseases = cursor.fetchall()
    
    # 取得 URL 參數（支援前後端混合過濾）
    doctor_id = request.args.get("doctor_id", type=int)
    disease_id = request.args.get("disease_id", type=int)
    search_keyword = request.args.get("search", "").strip()
    status_filter = request.args.get("status", "").strip()

    # 建構查詢
    # 預設顯示所有狀態，使用者可以透過 status 篩選器選擇特定狀態
    query = """
        SELECT p.*, d.name as doctor_name, dis.name as disease_name
        FROM patients p
        LEFT JOIN doctors d ON p.doctor_id = d.id
        LEFT JOIN diseases dis ON p.disease_id = dis.id
        WHERE 1=1
    """
    params = []

    if status_filter:
        # 篩選特定狀態值（包含 NULL/空字串的患者用「未選擇」選項，這裡只用 IN 篩選明確狀態）
        query += " AND p.status = ?"
        params.append(status_filter)
    # else: 顯示全部狀態

    if doctor_id:
        query += " AND p.doctor_id = ?"
        params.append(doctor_id)

    if disease_id:
        query += " AND p.disease_id = ?"
        params.append(disease_id)

    # 每位病患目前正在使用的藥物（關鍵字比對與卡片顯示共用）
    current_medicines = get_current_medicines(cursor)

    if search_keyword:
        fragment, keyword_params = keyword_condition(search_keyword, current_medicines)
        query += fragment
        params.extend(keyword_params)

    # 隱藏狀態的病患排到最後，其餘依 id DESC（最新在前）
    query += " ORDER BY CASE WHEN p.status = '隱藏' THEN 1 ELSE 0 END, p.id DESC"

    cursor.execute(query, params)
    patients = cursor.fetchall()

    conn.close()
    return render_template("all_patients.html",
                           doctors=doctors,
                           diseases=diseases,
                           patients=patients,
                           selected_doctor_id=doctor_id,
                           selected_disease_id=disease_id,
                           selected_status=status_filter,
                           search_keyword=search_keyword,
                           current_medicines=current_medicines)


# ===========================================================================
# 頁面路由 - 醫師與病患
# ===========================================================================

@app.route("/doctor/<int:doctor_id>/disease/<int:disease_id>")
def doctor_patients(doctor_id, disease_id):
    """醫師的特定疾病病患列表頁面"""
    conn = get_connection()
    cursor = conn.cursor()

    # 取得該醫師該疾病的病患
    cursor.execute("SELECT * FROM patients WHERE doctor_id=? AND disease_id=? ORDER BY id", (doctor_id, disease_id))
    patients = cursor.fetchall()

    # 取得醫師資訊
    cursor.execute("SELECT * FROM doctors WHERE id=?", (doctor_id,))
    doctor = cursor.fetchone()

    # 取得疾病資訊
    cursor.execute("SELECT * FROM diseases WHERE id=?", (disease_id,))
    disease = cursor.fetchone()

    conn.close()
    return render_template("doctor_disease_patients.html", doctor=doctor, disease=disease, patients=patients)


@app.route("/doctor/<int:doctor_id>")
def doctor(doctor_id):
    """醫師詳細頁面 - 顯示該醫師負責的所有疾病"""
    conn = get_connection()
    cursor = conn.cursor()

    # 取得所有疾病
    cursor.execute("SELECT * FROM diseases ORDER BY id")
    diseases = cursor.fetchall()

    # 取得醫師資訊
    cursor.execute("SELECT * FROM doctors WHERE id=?", (doctor_id,))
    doctor = cursor.fetchone()

    conn.close()

    if doctor is None:
        return "醫師不存在", 404

    return render_template("doctor.html", doctor=doctor, diseases=diseases)


@app.route("/patient/<int:patient_id>")
def patient_detail(patient_id):
    """病患詳細資料頁面"""
    conn = get_connection()
    cursor = conn.cursor()

    # 取得病患基本資訊
    cursor.execute("SELECT * FROM patients WHERE id = ?", (patient_id,))
    patient_row = cursor.fetchone()
    if patient_row is None:
        conn.close()
        return "病人不存在", 404
    patient = dict(patient_row)
    
    # 安全解析生日
    birthday = safe_date(patient.get("birthday"))
    if birthday:
        patient["birthday"] = birthday

    # 計算年齡（格式：X歲Y個月Z天）
    if patient and patient['birthday']:
        try:
            birth_date = datetime.strptime(patient['birthday'], '%Y-%m-%d')
            today = datetime.now()
            
            # 計算年、月、日
            years = today.year - birth_date.year
            months = today.month - birth_date.month
            days = today.day - birth_date.day
            
            # 處理負的天數
            if days < 0:
                months -= 1
                # 取得上個月的最後一天
                import calendar
                last_month = today.month - 1 if today.month > 1 else 12
                year_for_month = today.year if today.month > 1 else today.year - 1
                days += calendar.monthrange(year_for_month, last_month)[1]
            
            # 處理負的月數
            if months < 0:
                years -= 1
                months += 12
            
            # 格式化年齡字串
            if years > 0:
                if months > 0 or days > 0:
                    patient['age'] = f"{years}歲 {months}個月 {days}天"
                else:
                    patient['age'] = f"{years}歲"
            elif months > 0:
                if days > 0:
                    patient['age'] = f"{months}個月 {days}天"
                else:
                    patient['age'] = f"{months}個月"
            else:
                patient['age'] = f"{days}天"
        except Exception:
            pass

    # 取得負責醫師名稱
    cursor.execute("SELECT * FROM doctors WHERE id = ?", (patient['doctor_id'],))
    doctor = cursor.fetchone()
    patient["doctor_name"] = doctor["name"] if doctor else "-"

    # 取得疾病名稱
    cursor.execute("SELECT * FROM diseases WHERE id = ?", (patient['disease_id'],))
    disease = cursor.fetchone()
    patient["disease_name"] = disease["name"] if disease else "-"

    # 取得最新傳統用藥記錄
    cursor.execute("""
        SELECT *
        FROM traditional_medicine_record
        WHERE patient_id = ?
        ORDER BY id DESC
    """, (patient_id,))
    traditional_medicine_record = cursor.fetchall()

    if traditional_medicine_record:
        last_traditional_medicine_record = dict(traditional_medicine_record[0])
        last_traditional_medicine_record["type"] = "traditional"
    else:
        last_traditional_medicine_record = None

    # 取得最新生物製劑記錄
    cursor.execute("""
        SELECT *
        FROM biological_medicine_record
        WHERE patient_id = ?
        ORDER BY id DESC
    """, (patient_id,))
    biological_medicine_record = cursor.fetchall()

    if biological_medicine_record:
        last_biological_medicine_record = dict(biological_medicine_record[0])
        last_biological_medicine_record["type"] = "biological"
    else:
        last_biological_medicine_record = None

    # 比較回診日期，決定要顯示哪一個
    last_traditional_medicine_record_date = datetime.strptime(
        last_traditional_medicine_record["followup_date"], '%Y-%m-%d') if last_traditional_medicine_record else None
    last_biological_medicine_record_date = datetime.strptime(
        last_biological_medicine_record["followup_date"], '%Y-%m-%d') if last_biological_medicine_record else None

    if last_traditional_medicine_record_date and last_biological_medicine_record_date:
        if last_traditional_medicine_record_date > last_biological_medicine_record_date:
            last_medicine_record = last_traditional_medicine_record
            cursor.execute("SELECT * FROM traditional_medicine_record WHERE record_id = ? AND patient_id = ? ORDER BY id DESC",
                          (last_medicine_record["record_id"], patient_id))
            medicine_record = cursor.fetchall()
        else:
            last_medicine_record = last_biological_medicine_record
            cursor.execute("SELECT * FROM biological_medicine_record WHERE record_id = ? AND patient_id = ? ORDER BY id DESC",
                          (last_medicine_record["record_id"], patient_id))
            medicine_record = cursor.fetchall()
    elif last_traditional_medicine_record_date:
        last_medicine_record = last_traditional_medicine_record
        cursor.execute("SELECT * FROM traditional_medicine_record WHERE record_id = ? AND patient_id = ? ORDER BY id DESC",
                       (last_medicine_record["record_id"], patient_id))
        medicine_record = cursor.fetchall()
    elif last_biological_medicine_record_date:
        last_medicine_record = last_biological_medicine_record
        cursor.execute("SELECT * FROM biological_medicine_record WHERE record_id = ? AND patient_id = ? ORDER BY id DESC",
                      (last_medicine_record["record_id"], patient_id))
        medicine_record = cursor.fetchall()
    else:
        last_medicine_record = None
        medicine_record = None

    # 透過 medicine_id 取得藥物名稱（name 欄位現在儲存的是 ID）
    if last_medicine_record:
        medicine_id = last_medicine_record.get("name")
        medicine_type = last_medicine_record.get("type")
        if medicine_id:
            if medicine_type == "traditional":
                cursor.execute("SELECT name FROM traditional_medicines WHERE id = ?", (medicine_id,))
            else:
                cursor.execute("SELECT name FROM biological_medicines WHERE id = ?", (medicine_id,))
            medicine_row = cursor.fetchone()
            if medicine_row:
                last_medicine_record["display_name"] = medicine_row["name"]
            else:
                last_medicine_record["display_name"] = medicine_id  # 如果找不到就用 ID

    # 取得檢查項目列表
    cursor.execute("SELECT * FROM examinations WHERE disable IS NULL OR disable = 0")
    examinations = cursor.fetchall()

    # 取得病患的檢查記錄
    cursor.execute("""
        SELECT *
        FROM examination_record
        WHERE patient_id = ?
        ORDER BY check_date DESC
    """, (patient_id,))
    examination_record = cursor.fetchall()

    # 將檢查記錄依項目名稱分組
    examination_record_dict = {}
    for record in examination_record:
        examination_record_dict.setdefault(record["name"], [])
        examination_record_dict[record["name"]].append(record)

    # 取得所有藥物列表（用於表單）
    cursor.execute("SELECT * FROM traditional_medicines ORDER BY id")
    traditional_medicines = cursor.fetchall()

    cursor.execute("SELECT * FROM biological_medicines ORDER BY id")
    biological_medicines = cursor.fetchall()

    # 取得額外藥物列表（用於勾選）
    cursor.execute("SELECT * FROM additional_medicines WHERE disable IS NULL OR disable = 0 ORDER BY id")
    additional_medicines = cursor.fetchall()

    # 取得聯絡人列表
    cursor.execute("SELECT * FROM patient_contacts WHERE patient_id = ? ORDER BY id ASC", (patient_id,))
    contacts = cursor.fetchall()

    conn.close()

    if patient is None:
        return "病人不存在", 404

    return render_template("patient_detail.html",
                           patient=patient,
                           last_medicine_record=last_medicine_record,
                           medicine_record=medicine_record,
                           examination_record=examination_record,
                           examination_record_dict=examination_record_dict,
                           examinations=examinations,
                           biological_medicines=biological_medicines,
                           traditional_medicines=traditional_medicines,
                           additional_medicines=additional_medicines,
                           contacts=contacts)


@app.route("/history/examination/<int:patient_id>")
def all_examination_record(patient_id):
    """病患檢查歷史紀錄頁面"""
    conn = get_connection()
    cursor = conn.cursor()

    # 取得病患資訊
    cursor.execute("SELECT * FROM patients WHERE id = ?", (patient_id,))
    patient = cursor.fetchone()

    # 取得檢查歷史記錄
    cursor.execute("""
        SELECT * FROM examination_record
        WHERE patient_id = ?
        ORDER BY check_date DESC, id DESC
    """, (patient_id,))
    examination_history = cursor.fetchall()

    conn.close()
    return render_template("examination_history.html", patient=patient, examination_history=examination_history)


@app.route("/history/medicine/<int:patient_id>")
def all_medicine_record(patient_id):
    """病患用藥歷史紀錄頁面"""
    conn = get_connection()
    cursor = conn.cursor()

    # 取得病患資訊
    cursor.execute("SELECT * FROM patients WHERE id = ?", (patient_id,))
    patient = cursor.fetchone()

    # 取得傳統用藥記錄
    cursor.execute("SELECT * FROM traditional_medicine_record WHERE patient_id = ? ORDER BY id ASC", (patient_id,))
    traditional_medicine_record = cursor.fetchall()

    # 取得生物製劑記錄
    cursor.execute("SELECT * FROM biological_medicine_record WHERE patient_id = ? ORDER BY id ASC", (patient_id,))
    biological_medicine_record = cursor.fetchall()

    # 批次載入所有藥物名稱（消除 N+1 查詢）
    # 注意：traditional_medicines 與 biological_medicines 的 id 各自從 1 開始，
    #       因此必須分別建立對照表。若合併成同一個 dict，後查詢的生物製劑會
    #       覆蓋掉同 id 的傳統用藥，導致「藥物類型」與「藥物名稱」錯配。
    traditional_ids = {r["name"] for r in traditional_medicine_record if r["name"]}
    biological_ids = {r["name"] for r in biological_medicine_record if r["name"]}

    traditional_name_map = {}
    if traditional_ids:
        placeholders = ",".join("?" * len(traditional_ids))
        cursor.execute(
            f"SELECT id, name FROM traditional_medicines WHERE id IN ({placeholders})",
            list(traditional_ids)
        )
        for r in cursor.fetchall():
            traditional_name_map[r["id"]] = r["name"]

    biological_name_map = {}
    if biological_ids:
        placeholders = ",".join("?" * len(biological_ids))
        cursor.execute(
            f"SELECT id, name FROM biological_medicines WHERE id IN ({placeholders})",
            list(biological_ids)
        )
        for r in cursor.fetchall():
            biological_name_map[r["id"]] = r["name"]

    # 將 list 反轉，使 pop() 拿最新（ORDER BY id ASC → reverse 後 pop() = 最新）
    trad_stack = [dict(r) for r in traditional_medicine_record]
    trad_stack.reverse()
    bio_stack = [dict(r) for r in biological_medicine_record]
    bio_stack.reverse()

    def _safe_date(s):
        """安全解析日期字串"""
        if not s:
            return None
        try:
            return datetime.strptime(s, "%Y-%m-%d")
        except (ValueError, TypeError):
            return None

    # 合併所有記錄，加入 type 與 display_name
    # 注意：name 欄位為 TEXT 型別，而名稱對照表的 key 來自 INTEGER id，
    #       需統一轉為整數後查詢，否則會取不到藥物名稱而顯示數字 id
    all_records = []
    for r in trad_stack:
        r["type"] = "traditional"
        mid = r.get("name")
        r["display_name"] = traditional_name_map.get(
            safe_int(mid), str(mid) if mid else ""
        )
        all_records.append(r)
    for r in bio_stack:
        r["type"] = "biological"
        mid = r.get("name")
        r["display_name"] = biological_name_map.get(
            safe_int(mid), str(mid) if mid else ""
        )
        all_records.append(r)

    # 以 type（traditional 先）+ display_name + 日期（最新優先）排序
    all_records.sort(key=lambda r: (
        0 if r["type"] == "traditional" else 1,
        r["display_name"] or "",
        -(_safe_date(r["followup_date"]) or datetime.min).toordinal()
    ))

    # 依 (type, display_name) 分組
    # 分組鍵必須包含 type，否則傳統用藥與生物製劑若恰巧同名會被併成同一組，
    # 導致群組標題的「藥物類型」與實際內容不符
    groups = []
    current_group = None
    for record in all_records:
        group_key = (record["type"], record["display_name"])
        if current_group is None or current_group["key"] != group_key:
            if current_group is not None:
                groups.append(current_group)
            current_group = {
                "key": group_key,
                "type": record["type"],
                "display_name": record["display_name"],
                "records": [record]
            }
        else:
            current_group["records"].append(record)
    if current_group is not None:
        groups.append(current_group)

    # 取得額外藥物列表（用於勾選）
    cursor.execute("SELECT * FROM additional_medicines WHERE disable IS NULL OR disable = 0 ORDER BY id")
    additional_medicines = cursor.fetchall()

    conn.close()
    return render_template("history.html", patient=patient, groups=groups, additional_medicines=additional_medicines)

@app.route("/add_patient", methods=["GET", "POST"])
def add_patient():
    """新增病患頁面"""
    doctor_id = request.args.get("doctor_id")
    disease_id = request.args.get("disease_id")
    conn = get_connection()
    cursor = conn.cursor()

    # 取得醫師列表
    cursor.execute("SELECT * FROM doctors ORDER BY id")
    doctors = cursor.fetchall()

    # 取得疾病列表
    cursor.execute("SELECT * FROM diseases ORDER BY id")
    diseases = cursor.fetchall()

    if request.method == "POST":
        data = request.form
        name = data["name"]
        id_number = data["id_number"]
        gender = data["gender"]
        birthday = datetime.strptime(data["birthday"].replace("/", "-"), "%Y-%m-%d").strftime("%Y-%m-%d")
        medical_record_number = data["medical_record_number"]
        doctor_id = data["doctor_id"]
        disease_id = data["disease_id"]
        phone = data["phone"]
        mobile = data["mobile"]
        city = data["city"]
        district = data["district"]
        address = data["address"]
        status = data["status"]
        remark = data.get("remark", "")

        # 檢查病患是否已存在
        cursor.execute("SELECT id FROM patients WHERE id_number = ?", (id_number,))
        exists = cursor.fetchone() is not None
        if exists:
            return render_template("add_patient.html",
                                   doctors=doctors,
                                   diseases=diseases,
                                   doctor_id=int(doctor_id) if doctor_id else None,
                                   disease_id=int(disease_id) if disease_id else None,
                                   error="此病人已經存在資料庫中")

        # 新增病患資料
        new_patient_data = {
            "name": name, "gender": gender, "birthday": birthday, "phone": phone, 
            "mobile": mobile, "medical_record_number": medical_record_number, 
            "id_number": id_number, "city": city, "district": district, "address": address,
            "doctor_id": doctor_id, "disease_id": disease_id, "status": status, "remark": remark
        }
        cursor.execute("""INSERT INTO patients
        (name, gender, birthday, phone, mobile, medical_record_number, id_number, city, district, address, doctor_id, disease_id, status, remark) VALUES
        (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                      (name, gender, birthday, phone, mobile, medical_record_number, id_number, city, district, address, doctor_id, disease_id, status, remark))
        record_id = cursor.lastrowid
        new_patient_data["id"] = record_id

        # 批次新增聯絡人
        contact_relationships = request.form.getlist("contact_relationship[]")
        contact_names = request.form.getlist("contact_name[]")
        contact_phones = request.form.getlist("contact_phone[]")

        for rel, cname, cphone in zip(contact_relationships, contact_names, contact_phones):
            if rel and rel.strip() and cname and cname.strip():
                cursor.execute("""
                    INSERT INTO patient_contacts (patient_id, relationship, name, phone)
                    VALUES (?, ?, ?, ?)
                """, (record_id, rel.strip(), cname.strip(), cphone.strip() if cphone else ""))
                contact_record_id = cursor.lastrowid
                log_db_action(
                    cursor,
                    action="INSERT",
                    table_name="patient_contacts",
                    record_id=contact_record_id,
                    old_data=None,
                    new_data={
                        "id": contact_record_id,
                        "patient_id": record_id,
                        "relationship": rel.strip(),
                        "name": cname.strip(),
                        "phone": cphone.strip() if cphone else ""
                    },
                    sql_statement=f"INSERT INTO patient_contacts (patient_id, relationship, name, phone) VALUES ({record_id}, '{rel.strip()}', '{cname.strip()}', '{cphone.strip() if cphone else ''}')",
                    operator="web",
                    ip_address=flask_request.remote_addr
                )

        conn.commit()

        # 記錄審計日誌
        log_db_action(
            cursor,
            action="INSERT",
            table_name="patients",
            record_id=record_id,
            old_data=None,
            new_data=new_patient_data,
            sql_statement="INSERT INTO patients ...",
            operator="web",
            ip_address=flask_request.remote_addr
        )
        conn.commit()
        conn.close()

        # 新增成功後導向所有病患列表（保留篩選條件）
        return redirect(url_for("all_patients", doctor_id=doctor_id, disease_id=disease_id))

    conn.close()
    return render_template("add_patient.html",
                           doctors=doctors,
                           diseases=diseases,
                           doctor_id=int(doctor_id) if doctor_id else None,
                           disease_id=int(disease_id) if disease_id else None)


# ===========================================================================
# API 路由 - 新增操作
# ===========================================================================

@app.route("/api/add/doctors", methods=["POST"])
def api_add_doctors():
    """新增醫師 API"""
    data = request.get_json()
    name = data.get("inputName")
    
    # 必填欄位驗證
    if not name or not name.strip():
        return {"success": False, "message": "請輸入醫師名稱"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("INSERT INTO doctors (name) VALUES (?)", (name.strip(),))
    record_id = cursor.lastrowid
    conn.commit()
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="INSERT",
        table_name="doctors",
        record_id=record_id,
        old_data=None,
        new_data={"id": record_id, "name": name.strip()},
        sql_statement=f"INSERT INTO doctors (name) VALUES ('{name.strip()}')",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()

    logger.info(f"新增醫師: id={record_id}, name={name}")
    return {"success": True}


@app.route("/api/add/diseases", methods=["POST"])
def api_add_diseases():
    """新增疾病 API"""
    data = request.get_json()
    name = data.get("inputName")
    
    # 必填欄位驗證
    if not name or not name.strip():
        return {"success": False, "message": "請輸入疾病名稱"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("INSERT INTO diseases (name) VALUES (?)", (name.strip(),))
    record_id = cursor.lastrowid
    conn.commit()
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="INSERT",
        table_name="diseases",
        record_id=record_id,
        old_data=None,
        new_data={"id": record_id, "name": name.strip()},
        sql_statement=f"INSERT INTO diseases (name) VALUES ('{name.strip()}')",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()

    logger.info(f"新增疾病: id={record_id}, name={name}")
    return {"success": True}


@app.route("/api/add/examinations", methods=["POST"])
def api_add_examinations():
    """新增檢查項目 API"""
    data = request.get_json()
    name = data.get("inputName")
    interval = data.get("inputInterval")
    
    # 必填欄位驗證
    if not name or not name.strip():
        return {"success": False, "message": "請輸入檢查項目名稱"}, 400
    if not interval or not interval.strip():
        return {"success": False, "message": "請輸入檢查間隔週數"}, 400
    try:
        interval_int = int(interval)
        if interval_int <= 0:
            return {"success": False, "message": "檢查間隔必須大於0"}, 400
    except ValueError:
        return {"success": False, "message": "檢查間隔必須為數字"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("INSERT INTO examinations (name, interval) VALUES (?, ?)", (name.strip(), interval_int))
    record_id = cursor.lastrowid
    conn.commit()
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="INSERT",
        table_name="examinations",
        record_id=record_id,
        old_data=None,
        new_data={"id": record_id, "name": name.strip(), "interval": interval_int},
        sql_statement=f"INSERT INTO examinations (name, interval) VALUES ('{name.strip()}', {interval_int})",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()

    logger.info(f"新增檢查項目: id={record_id}, name={name}")
    return {"success": True}


@app.route("/api/add/medicines", methods=["POST"])
def api_add_medicines():
    """新增藥物 API"""
    data = request.get_json()
    name = data.get("inputName")
    mtype = data.get("selectMedicineType")
    followup_interval = data.get("inputInterval")
    first_apply_dose = data.get("firstApplyDose")
    continue_apply_dose = data.get("continueApplyDose")

    # 必填欄位驗證
    if not name or not name.strip():
        return {"success": False, "message": "請輸入藥物名稱"}, 400
    if not mtype:
        return {"success": False, "message": "請選擇藥物類型"}, 400
    
    # 類型驗證 - 使用白名單
    if mtype not in ("傳統用藥", "生物製劑"):
        return {"success": False, "message": "無效的藥物類型"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    if mtype == "傳統用藥":
        if not followup_interval or not followup_interval.strip():
            conn.close()
            return {"success": False, "message": "請輸入回診間隔週數"}, 400
        try:
            interval_int = int(followup_interval)
        except ValueError:
            conn.close()
            return {"success": False, "message": "回診間隔必須為數字"}, 400
        cursor.execute("INSERT INTO traditional_medicines (name, followup_interval, type) VALUES (?, ?, ?)",
                      (name.strip(), interval_int, mtype))
        record_id = cursor.lastrowid
        table_name = "traditional_medicines"
        new_data = {"id": record_id, "name": name.strip(), "followup_interval": interval_int, "type": mtype}
    elif mtype == "生物製劑":
        if not first_apply_dose or not continue_apply_dose:
            conn.close()
            return {"success": False, "message": "請輸入申請針數"}, 400
        try:
            first_dose = int(first_apply_dose)
            continue_dose = int(continue_apply_dose)
        except ValueError:
            conn.close()
            return {"success": False, "message": "申請針數必須為數字"}, 400
        cursor.execute("INSERT INTO biological_medicines (name, first_apply_dose, continue_apply_dose, type) VALUES (?, ?, ?, ?)",
                      (name.strip(), first_dose, continue_dose, mtype))
        record_id = cursor.lastrowid
        table_name = "biological_medicines"
        new_data = {"id": record_id, "name": name.strip(), "first_apply_dose": first_dose, "continue_apply_dose": continue_dose, "type": mtype}

    conn.commit()
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="INSERT",
        table_name=table_name,
        record_id=record_id,
        old_data=None,
        new_data=new_data,
        sql_statement=f"INSERT INTO {table_name} ...",  # 簡化 SQL
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()

    logger.info(f"新增藥物: table={table_name}, id={record_id}, name={name}")
    return {"success": True}


@app.route("/api/add/additional_medicines", methods=["POST"])
def api_add_additional_medicines():
    """新增額外藥物 API"""
    data = request.get_json()
    name = data.get("inputName")

    # 必填欄位驗證
    if not name or not name.strip():
        return {"success": False, "message": "請輸入藥物名稱"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("INSERT INTO additional_medicines (name) VALUES (?)", (name.strip(),))
    record_id = cursor.lastrowid
    conn.commit()
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="INSERT",
        table_name="additional_medicines",
        record_id=record_id,
        old_data=None,
        new_data={"id": record_id, "name": name.strip()},
        sql_statement=f"INSERT INTO additional_medicines (name) VALUES ('{name.strip()}')",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()

    logger.info(f"新增額外藥物: id={record_id}, name={name}")
    return {"success": True}


# ===========================================================================
# API 路由 - 待辦事項
# ===========================================================================

@app.route("/api/add/todo", methods=["POST"])
def api_add_todo():
    """新增待辦事項 API"""
    data = request.get_json()
    content = data.get("content")

    # 必填欄位驗證
    if not content or not content.strip():
        return {"success": False, "message": "請輸入待辦內容"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("INSERT INTO todos (content, is_done) VALUES (?, ?)", (content.strip(), 0))
    record_id = cursor.lastrowid
    conn.commit()

    # 記錄審計日誌
    log_db_action(
        cursor,
        action="INSERT",
        table_name="todos",
        record_id=record_id,
        old_data=None,
        new_data={"id": record_id, "content": content.strip(), "is_done": 0},
        sql_statement=f"INSERT INTO todos (content, is_done) VALUES ('{content.strip()}', 0)",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()

    logger.info(f"新增待辦事項: id={record_id}, content={content}")
    return {"success": True, "id": record_id}


@app.route("/api/update/todo/<int:todo_id>", methods=["POST"])
def api_update_todo(todo_id):
    """更新待辦事項 API"""
    data = request.get_json()
    content = data.get("content")
    is_done = data.get("is_done")

    conn = get_connection()
    cursor = conn.cursor()

    # 取得舊資料
    cursor.execute("SELECT * FROM todos WHERE id = ?", (todo_id,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到待辦事項"}, 404
    old_data = dict(old_data_row)

    new_data = dict(old_data)

    # 更新內容
    if content is not None and content.strip():
        cursor.execute("UPDATE todos SET content = ? WHERE id = ?", (content.strip(), todo_id))
        new_data["content"] = content.strip()

    # 更新完成狀態
    if is_done is not None:
        cursor.execute("UPDATE todos SET is_done = ? WHERE id = ?", (1 if is_done else 0, todo_id))
        new_data["is_done"] = 1 if is_done else 0

    conn.commit()

    # 記錄審計日誌
    log_db_action(
        cursor,
        action="UPDATE",
        table_name="todos",
        record_id=todo_id,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE todos WHERE id = {todo_id}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()

    logger.info(f"更新待辦事項: id={todo_id}, content={new_data['content']}, is_done={new_data['is_done']}")
    return {"success": True}


@app.route("/api/delete/todo/<int:todo_id>", methods=["DELETE"])
def api_delete_todo(todo_id):
    """刪除待辦事項 API"""
    data = request.get_json()
    id_ = data.get("id")

    conn = get_connection()
    cursor = conn.cursor()

    # 取得舊資料
    cursor.execute("SELECT * FROM todos WHERE id = ?", (todo_id,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到待辦事項"}, 404
    old_data = dict(old_data_row)

    cursor.execute("DELETE FROM todos WHERE id = ?", (todo_id,))
    conn.commit()

    # 記錄審計日誌
    log_db_action(
        cursor,
        action="DELETE",
        table_name="todos",
        record_id=todo_id,
        old_data=old_data,
        new_data=None,
        sql_statement=f"DELETE FROM todos WHERE id = {todo_id}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()

    logger.info(f"刪除待辦事項: id={todo_id}")
    return {"success": True}


@app.route("/api/add/medicine_record", methods=["POST"])
def api_add_medicine_record():
    """新增用藥記錄 API"""
    data = request.form
    patient_id = data.get("patient-id")
    medicine_id = data.get("medicine-name")  # 改為使用 medicine_id
    medicine_type = data.get("medicine-type")
    apply_type = data.get("apply-type")
    last_followup_date = data.get("last-followup-date")
    next_followup_date = data.get("next-followup-date")
    dose = data.get("dose")
    remark = data.get("remark")
    additional_medicine = data.get("additional-medicine")

    # 驗證 medicine_id
    if not medicine_id:
        return {"success": False, "message": "請選擇藥物"}

    conn = get_connection()
    cursor = conn.cursor()

    # 檢查病患是否存在
    cursor.execute("SELECT id FROM patients WHERE id = ?", (patient_id,))
    if cursor.fetchone() is None:
        conn.close()
        return {"success": False, "message": "病人不存在"}

    # 檢查病患是否為隱藏狀態（隱藏病患不允許新增用藥記錄）
    cursor.execute("SELECT status FROM patients WHERE id = ?", (patient_id,))
    status_row = cursor.fetchone()
    if status_row and status_row["status"] == "隱藏":
        conn.close()
        return {"success": False, "message": "此病患已隱藏，無法新增用藥記錄"}, 403

    # 檢查是否有現有記錄，否則建立新的 record_id
    cursor.execute("SELECT record_id FROM traditional_medicine_record WHERE patient_id = ? ORDER BY id DESC", (patient_id,))
    last_traditional_record = cursor.fetchone()

    cursor.execute("SELECT record_id FROM biological_medicine_record WHERE patient_id = ? ORDER BY id DESC", (patient_id,))
    last_biological_record = cursor.fetchone()

    last_record_id = max(
        last_traditional_record["record_id"] if last_traditional_record else 0,
        last_biological_record["record_id"] if last_biological_record else 0
    )
    record_id = last_record_id + 1

    table_name = ""
    new_data = {}
    if medicine_type == "traditional":
        # 取得藥物名稱用於顯示
        cursor.execute("SELECT name FROM traditional_medicines WHERE id = ?", (medicine_id,))
        medicine = cursor.fetchone()
        if medicine is None:
            conn.close()
            return {"success": False, "message": "找不到指定的藥物"}
        
        cursor.execute("""
            INSERT INTO traditional_medicine_record (record_id, patient_id, name, followup_date, next_followup_date, remark, additional_medicine)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (record_id, patient_id, medicine_id, last_followup_date, next_followup_date, remark, additional_medicine or ""))
        table_name = "traditional_medicine_record"
        new_data = {"record_id": record_id, "patient_id": patient_id, "name": medicine_id, 
                   "followup_date": last_followup_date, "next_followup_date": next_followup_date, "remark": remark, "additional_medicine": additional_medicine or ""}

    elif medicine_type == "biological":
        # 取得初始針數 - 使用白名單驗證欄位名稱
        if apply_type not in ("first", "continue"):
            conn.close()
            return {"success": False, "message": "無效的申請類型"}
        apply_column = "first_apply_dose" if apply_type == "first" else "continue_apply_dose"
        # 使用 id 查詢藥物
        cursor.execute(f"SELECT {apply_column} AS apply_dose FROM biological_medicines WHERE id = ?", (medicine_id,))
        biological_medicine = cursor.fetchone()
        
        if biological_medicine is None:
            conn.close()
            return {"success": False, "message": "找不到指定的藥物"}

        cursor.execute("""
            INSERT INTO biological_medicine_record (record_id, patient_id, name, apply_type, remain_dose, followup_date, next_followup_date, remark, additional_medicine)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (record_id, patient_id, medicine_id, apply_type, biological_medicine["apply_dose"], last_followup_date, next_followup_date, remark, additional_medicine or ""))
        table_name = "biological_medicine_record"
        new_data = {"record_id": record_id, "patient_id": patient_id, "name": medicine_id,
                   "apply_type": apply_type, "remain_dose": biological_medicine["apply_dose"],
                   "followup_date": last_followup_date, "next_followup_date": next_followup_date, "remark": remark, "additional_medicine": additional_medicine or ""}

    record_id_db = cursor.lastrowid
    new_data["id"] = record_id_db
    conn.commit()
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="INSERT",
        table_name=table_name,
        record_id=record_id_db,
        old_data=None,
        new_data=new_data,
        sql_statement=f"INSERT INTO {table_name} ...",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/add/followup_record", methods=["POST"])
def api_add_followup_record():
    """新增回診記錄 API"""
    data = request.form
    patient_id = data.get("patient-id")
    record_id = data.get("record-id")
    name = data.get("name")
    followup_date = data.get("followup-date")
    next_followup_date = data.get("next-followup-date")
    remark = data.get("remark")
    medicine_type = data.get("medicine-type")
    remain_dose = data.get("remain-dose")
    additional_medicine = data.get("additional-medicine")

    # 必填欄位驗證
    if not all([patient_id, record_id, name, followup_date, next_followup_date, medicine_type]):
        return {"success": False, "message": "缺少必要欄位"}, 400
    
    # 類型驗證 - 使用白名單防止 SQL 注入
    if medicine_type not in ("biological", "traditional"):
        return {"success": False, "message": "無效的藥物類型"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    # 檢查病患是否為隱藏狀態（隱藏病患不允許新增回診記錄）
    cursor.execute("SELECT status FROM patients WHERE id = ?", (patient_id,))
    status_row = cursor.fetchone()
    if status_row and status_row["status"] == "隱藏":
        conn.close()
        return {"success": False, "message": "此病患已隱藏，無法新增回診記錄"}, 403

    table_name = ""
    new_data = {}
    # 安全轉換 remain_dose 為整數
    safe_remain_dose = safe_int(remain_dose)
    if medicine_type == "biological":
        cursor.execute("""
            INSERT INTO biological_medicine_record (record_id, patient_id, name, remain_dose, followup_date, next_followup_date, remark, additional_medicine)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (record_id, patient_id, name, safe_remain_dose, followup_date, next_followup_date, remark or "", additional_medicine or ""))
        table_name = "biological_medicine_record"
        new_data = {"record_id": record_id, "patient_id": patient_id, "name": name,
                   "remain_dose": safe_remain_dose, "followup_date": followup_date, 
                   "next_followup_date": next_followup_date, "remark": remark or "", "additional_medicine": additional_medicine or ""}
    else:
        cursor.execute("""
            INSERT INTO traditional_medicine_record (record_id, patient_id, name, followup_date, next_followup_date, remark, additional_medicine)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (record_id, patient_id, name, followup_date, next_followup_date, remark or "", additional_medicine or ""))
        table_name = "traditional_medicine_record"
        new_data = {"record_id": record_id, "patient_id": patient_id, "name": name,
                   "followup_date": followup_date, "next_followup_date": next_followup_date, "remark": remark or "", "additional_medicine": additional_medicine or ""}

    record_id_db = cursor.lastrowid
    new_data["id"] = record_id_db
    conn.commit()
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="INSERT",
        table_name=table_name,
        record_id=record_id_db,
        old_data=None,
        new_data=new_data,
        sql_statement=f"INSERT INTO {table_name} ...",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/add/exam_record", methods=["POST"])
def api_add_exam_record():
    """新增檢查記錄 API"""
    form = request.form
    exam_date = form.get("exam-date")
    exam_result = form.get("exam-result")
    exam_remark = form.get("exam-remark")
    exam_name = form.get("exam-name")
    patient_id = form.get("patient-id")

    # 必填欄位驗證
    if not exam_date:
        return {"success": False, "message": "請選擇檢查日期"}, 400
    if not exam_result:
        return {"success": False, "message": "請選擇檢查結果"}, 400
    if not exam_name:
        return {"success": False, "message": "檢查項目名稱錯誤"}, 400
    if not patient_id:
        return {"success": False, "message": "病患ID錯誤"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    # 檢查病患是否為隱藏狀態（隱藏病患不允許新增檢查記錄）
    cursor.execute("SELECT status FROM patients WHERE id = ?", (patient_id,))
    status_row = cursor.fetchone()
    if status_row and status_row["status"] == "隱藏":
        conn.close()
        return {"success": False, "message": "此病患已隱藏，無法新增檢查記錄"}, 403

    cursor.execute("""
        INSERT INTO examination_record (patient_id, name, check_date, result, remark)
        VALUES (?, ?, ?, ?, ?)
    """, (patient_id, exam_name, exam_date, exam_result, exam_remark or ""))
    record_id = cursor.lastrowid
    new_data = {"patient_id": patient_id, "name": exam_name, "check_date": exam_date,
                "result": exam_result, "remark": exam_remark or ""}
    new_data["id"] = record_id
    conn.commit()
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="INSERT",
        table_name="examination_record",
        record_id=record_id,
        old_data=None,
        new_data=new_data,
        sql_statement=f"INSERT INTO examination_record ...",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()

    return {"success": True}, 200


# ===========================================================================
# API 路由 - 查詢操作
# ===========================================================================

@app.route("/api/get/medicine_intervals", methods=["POST"])
def api_get_medicine_intervals():
    """取得藥物回診間隔 API"""
    conn = get_connection()
    cursor = conn.cursor()
    medicine_id = request.get_json().get("medicine_id")
    if not medicine_id:
        conn.close()
        return {"success": False, "message": "請提供藥物ID"}, 400
    
    cursor.execute("SELECT followup_interval FROM traditional_medicines WHERE id = ?",
                   (medicine_id,))
    traditional_medicine = cursor.fetchone()
    conn.close()
    
    if traditional_medicine is None:
        return {"success": False, "message": "找不到指定的藥物"}, 404
    return {"success": True, "intervals": traditional_medicine["followup_interval"]}

@app.route("/api/get/dose_count", methods=["POST"])
def api_get_dose_count():
    data = request.get_json()
    medicine_name = data.get("medicineName")
    apply_type = data.get("applyType")
    conn = get_connection()
    cursor = conn.cursor()
    if not medicine_name or apply_type not in ("first", "continue"):
        conn.close()
        return {"success": False, "message": "請提供藥物名稱"}, 400
    if apply_type == "first":
        column = "first_apply_dose"
    else:
        column = "continue_apply_dose"
    cursor.execute("SELECT {column} FROM biological_medicines WHERE name = ?".format(column=column), (medicine_name,))
    dose_count = cursor.fetchone()
    return {"success": True, "dose_count": dose_count[column]}

# ===========================================================================
# API 路由 - 更新操作
# ===========================================================================

@app.route("/api/update/patient_info", methods=["POST"])
def api_update_patient_info():
    """更新病患資訊 API"""
    data = request.form
    patient_id = data.get("patient_id")
    name = data.get("name")
    birthday = data.get("birthday")
    phone = data.get("phone")
    mobile = data.get("mobile")
    medical_record_number = data.get("medical_record_number")
    id_number = data.get("id_number")
    city = data.get("city")
    district = data.get("district")
    address = data.get("address")
    doctor = data.get("doctor")
    disease = data.get("disease")
    status = data.get("status")
    remark = data.get("remark")

    # 必填欄位驗證
    if not patient_id:
        return {"success": False, "message": "缺少病患ID"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    # 取得舊資料
    cursor.execute("SELECT * FROM patients WHERE id = ?", (patient_id,))
    patient_row = cursor.fetchone()
    if patient_row is None:
        conn.close()
        return {"success": False, "message": "找不到病患"}, 404
    old_data = dict(patient_row)

    # 取得醫師 ID
    cursor.execute("SELECT * FROM doctors WHERE name = ?", (doctor,))
    doctor_row = cursor.fetchone()
    if doctor_row is None:
        conn.close()
        return {"success": False, "message": "找不到指定的醫師"}, 404
    doctor_id = doctor_row["id"]

    # 取得疾病 ID
    cursor.execute("SELECT * FROM diseases WHERE name = ?", (disease,))
    disease_row = cursor.fetchone()
    if disease_row is None:
        conn.close()
        return {"success": False, "message": "找不到指定的疾病"}, 404
    disease_id = disease_row["id"]

    # 安全解析生日
    birthday_formatted = safe_date(birthday) if birthday else None

    # 準備新資料
    new_data = {
        "id": patient_id, "name": name, "birthday": birthday_formatted, "phone": phone, "mobile": mobile,
        "medical_record_number": medical_record_number, "id_number": id_number, "city": city,
        "district": district, "address": address, "doctor_id": doctor_id, "disease_id": disease_id, "status": status, "remark": remark
    }

    # 更新病患資料
    cursor.execute("""
        UPDATE patients
        SET name = ?, birthday = ?, phone = ?, mobile = ?, medical_record_number = ?, id_number = ?,
            city = ?, district = ?, address = ?, doctor_id = ?, disease_id = ?, status = ?, remark = ?
        WHERE id = ?
    """, (name, birthday_formatted, phone, mobile, medical_record_number, id_number, city, district, address,
          doctor_id, disease_id, status, remark, patient_id))
    conn.commit()
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="UPDATE",
        table_name="patients",
        record_id=patient_id,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE patients WHERE id = {patient_id}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/update/history", methods=["POST"])
def api_update_history():
    """更新用藥歷史記錄 API"""
    data = request.form
    record_id = data.get("record_id")
    patient_id = data.get("patient_id")
    id_ = data.get("id")
    type_ = data.get("type")
    followup_date = data.get("followup_date")
    remain_dose = data.get("remain_dose")
    remark = data.get("remark")
    additional_medicine = data.get("additional_medicine")

    conn = get_connection()
    cursor = conn.cursor()

    table_name = "traditional_medicine_record" if type_ != "biological" else "biological_medicine_record"
    
    # 取得舊資料
    cursor.execute(f"SELECT * FROM {table_name} WHERE id = ? AND patient_id = ? AND record_id = ?", (id_, patient_id, record_id))
    old_data_row = cursor.fetchone()
    print(id_, patient_id, record_id)
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到記錄"}, 404
    old_data = dict(old_data_row)

    # 安全轉換 remain_dose 為整數
    safe_remain_dose = safe_int(remain_dose) if type_ == "biological" else None
    
    # 準備新資料
    new_data = dict(old_data)
    if type_ == "biological":
        new_data["remain_dose"] = safe_remain_dose
    new_data["followup_date"] = followup_date
    new_data["remark"] = remark
    new_data["additional_medicine"] = additional_medicine if additional_medicine is not None else old_data.get("additional_medicine", "")

    # 執行更新
    if type_ == "biological":
        query = "UPDATE biological_medicine_record SET followup_date = ?, remain_dose = ?, remark = ?, additional_medicine = ? WHERE id = ? AND patient_id = ? AND record_id = ?"
        cursor.execute(query, (followup_date, safe_remain_dose, remark, additional_medicine if additional_medicine else "", id_, patient_id, record_id))
    else:
        query = "UPDATE traditional_medicine_record SET followup_date = ?, remark = ?, additional_medicine = ? WHERE id = ? AND patient_id = ? AND record_id = ?"
        cursor.execute(query, (followup_date, remark, additional_medicine if additional_medicine else "", id_, patient_id, record_id))

    conn.commit()
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="UPDATE",
        table_name=table_name,
        record_id=id_,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE {table_name} WHERE id = {id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/update/followup_record", methods=["POST"])
def api_update_followup_record():
    """更新回診記錄 API"""
    data = request.form
    record_id = data.get("record-id")
    patient_id = data.get("patient-id")
    medicine_type = data.get("medicine-type")
    followup_date = data.get("followup-date")
    next_followup_date = data.get("next-followup-date")
    remain_dose = data.get("remain-dose")
    remark = data.get("remark")
    additional_medicine = data.get("additional-medicine")

    # 必填欄位驗證
    if not record_id:
        return {"success": False, "message": "缺少記錄ID"}, 400
    if not patient_id:
        return {"success": False, "message": "缺少病患ID"}, 400
    if not medicine_type:
        return {"success": False, "message": "缺少藥物類型"}, 400

    # 類型驗證 - 白名單
    if medicine_type not in ("biological", "traditional"):
        return {"success": False, "message": "無效的藥物類型"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    # 檢查病患是否為隱藏狀態（隱藏病患不允許編輯用藥記錄）
    cursor.execute("SELECT status FROM patients WHERE id = ?", (patient_id,))
    status_row = cursor.fetchone()
    if status_row and status_row["status"] == "隱藏":
        conn.close()
        return {"success": False, "message": "此病患已隱藏，無法編輯用藥記錄"}, 403

    table_name = "biological_medicine_record" if medicine_type == "biological" else "traditional_medicine_record"

    # 取得舊資料
    cursor.execute(f"SELECT * FROM {table_name} WHERE id = ? AND patient_id = ?", (record_id, patient_id))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到記錄"}, 404
    old_data = dict(old_data_row)

    # 安全轉換 remain_dose 為整數
    safe_remain_dose = safe_int(remain_dose) if medicine_type == "biological" else None
    
    # 準備新資料
    new_data = dict(old_data)
    new_data["followup_date"] = followup_date if followup_date else old_data.get("followup_date")
    new_data["next_followup_date"] = next_followup_date if next_followup_date else old_data.get("next_followup_date")
    new_data["remark"] = remark if remark is not None else old_data.get("remark")
    new_data["additional_medicine"] = additional_medicine if additional_medicine is not None else old_data.get("additional_medicine", "")

    # 執行更新
    if medicine_type == "biological":
        new_data["remain_dose"] = safe_remain_dose if safe_remain_dose is not None else old_data.get("remain_dose")
        cursor.execute("""
            UPDATE biological_medicine_record
            SET followup_date = ?, next_followup_date = ?, remain_dose = ?, remark = ?, additional_medicine = ?
            WHERE id = ? AND patient_id = ?
        """, (new_data["followup_date"], new_data["next_followup_date"], new_data["remain_dose"], new_data["remark"], new_data["additional_medicine"], record_id, patient_id))
    else:
        cursor.execute("""
            UPDATE traditional_medicine_record
            SET followup_date = ?, next_followup_date = ?, remark = ?, additional_medicine = ?
            WHERE id = ? AND patient_id = ?
        """, (new_data["followup_date"], new_data["next_followup_date"], new_data["remark"], new_data["additional_medicine"], record_id, patient_id))

    conn.commit()

    # 記錄審計日誌
    log_db_action(
        cursor,
        action="UPDATE",
        table_name=table_name,
        record_id=record_id,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE {table_name} WHERE id = {record_id}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


# ===========================================================================
# API 路由 - 刪除操作
# ===========================================================================

@app.route("/api/delete/doctor", methods=["DELETE"])
def api_delete_doctor():
    """刪除醫師 API（軟刪除）"""
    data = request.get_json()
    id_ = data.get("id")

    conn = get_connection()
    cursor = conn.cursor()
    
    # 取得舊資料
    cursor.execute("SELECT * FROM doctors WHERE id = ?", (id_,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到醫師"}, 404
    old_data = dict(old_data_row)
    
    cursor.execute("UPDATE doctors SET disable = ? WHERE id = ?", (1, id_))
    
    # 記錄審計日誌
    new_data = dict(old_data)
    new_data["disable"] = 1
    log_db_action(
        cursor,
        action="UPDATE",
        table_name="doctors",
        record_id=id_,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE doctors SET disable=1 WHERE id={id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/delete/disease", methods=["DELETE"])
def api_delete_disease():
    """刪除疾病 API（軟刪除）"""
    data = request.get_json()
    id_ = data.get("id")

    conn = get_connection()
    cursor = conn.cursor()
    
    # 取得舊資料
    cursor.execute("SELECT * FROM diseases WHERE id = ?", (id_,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到疾病"}, 404
    old_data = dict(old_data_row)
    
    cursor.execute("UPDATE diseases SET disable = ? WHERE id = ?", (1, id_))
    
    # 記錄審計日誌
    new_data = dict(old_data)
    new_data["disable"] = 1
    log_db_action(
        cursor,
        action="UPDATE",
        table_name="diseases",
        record_id=id_,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE diseases SET disable=1 WHERE id={id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/update/doctor", methods=["POST"])
def api_update_doctor():
    """更新醫師 API"""
    data = request.get_json()
    id_ = data.get("id")
    name = data.get("name")
    
    # 必填欄位驗證
    if not id_:
        return {"success": False, "message": "缺少醫師ID"}, 400
    if not name or not name.strip():
        return {"success": False, "message": "請輸入醫師名稱"}, 400

    conn = get_connection()
    cursor = conn.cursor()
    
    # 取得舊資料
    cursor.execute("SELECT * FROM doctors WHERE id = ?", (id_,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到醫師"}, 404
    old_data = dict(old_data_row)
    
    cursor.execute("UPDATE doctors SET name = ? WHERE id = ?", (name.strip(), id_))
    
    # 記錄審計日誌
    new_data = dict(old_data)
    new_data["name"] = name.strip()
    log_db_action(
        cursor,
        action="UPDATE",
        table_name="doctors",
        record_id=id_,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE doctors SET name='{name.strip()}' WHERE id={id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/update/disease", methods=["POST"])
def api_update_disease():
    """更新疾病 API"""
    data = request.get_json()
    id_ = data.get("id")
    name = data.get("name")
    
    # 必填欄位驗證
    if not id_:
        return {"success": False, "message": "缺少疾病ID"}, 400
    if not name or not name.strip():
        return {"success": False, "message": "請輸入疾病名稱"}, 400

    conn = get_connection()
    cursor = conn.cursor()
    
    # 取得舊資料
    cursor.execute("SELECT * FROM diseases WHERE id = ?", (id_,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到疾病"}, 404
    old_data = dict(old_data_row)
    
    cursor.execute("UPDATE diseases SET name = ? WHERE id = ?", (name.strip(), id_))
    
    # 記錄審計日誌
    new_data = dict(old_data)
    new_data["name"] = name.strip()
    log_db_action(
        cursor,
        action="UPDATE",
        table_name="diseases",
        record_id=id_,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE diseases SET name='{name.strip()}' WHERE id={id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/update/examination", methods=["POST"])
def api_update_examination():
    """更新檢查項目 API"""
    data = request.get_json()
    id_ = data.get("id")
    name = data.get("name")
    interval = data.get("interval")
    
    # 必填欄位驗證
    if not id_:
        return {"success": False, "message": "缺少檢查項目ID"}, 400
    if not name or not name.strip():
        return {"success": False, "message": "請輸入檢查項目名稱"}, 400
    if not interval:
        return {"success": False, "message": "請輸入檢查間隔週數"}, 400
    try:
        interval_int = int(interval)
        if interval_int <= 0:
            return {"success": False, "message": "檢查間隔必須大於0"}, 400
    except ValueError:
        return {"success": False, "message": "檢查間隔必須為數字"}, 400

    conn = get_connection()
    cursor = conn.cursor()
    
    # 取得舊資料
    cursor.execute("SELECT * FROM examinations WHERE id = ?", (id_,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到檢查項目"}, 404
    old_data = dict(old_data_row)
    
    cursor.execute("UPDATE examinations SET name = ?, interval = ? WHERE id = ?", (name.strip(), interval_int, id_))
    
    # 記錄審計日誌
    new_data = dict(old_data)
    new_data["name"] = name.strip()
    new_data["interval"] = interval_int
    log_db_action(
        cursor,
        action="UPDATE",
        table_name="examinations",
        record_id=id_,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE examinations SET name='{name.strip()}', interval={interval_int} WHERE id={id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/update/medicine", methods=["POST"])
def api_update_medicine():
    """更新藥物 API"""
    data = request.get_json()
    id_ = data.get("id")
    name = data.get("name")
    mtype = data.get("type")
    followup_interval = data.get("followup_interval")
    first_apply_dose = data.get("first_apply_dose")
    continue_apply_dose = data.get("continue_apply_dose")

    # 必填欄位驗證
    if not id_:
        return {"success": False, "message": "缺少藥物ID"}, 400
    if not name or not name.strip():
        return {"success": False, "message": "請輸入藥物名稱"}, 400
    if not mtype:
        return {"success": False, "message": "請選擇藥物類型"}, 400
    
    # 類型驗證 - 使用白名單
    if mtype not in ("傳統用藥", "生物製劑"):
        return {"success": False, "message": "無效的藥物類型"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    if mtype == "傳統用藥":
        if not followup_interval:
            conn.close()
            return {"success": False, "message": "請輸入回診間隔週數"}, 400
        try:
            interval_int = int(followup_interval)
        except ValueError:
            conn.close()
            return {"success": False, "message": "回診間隔必須為數字"}, 400
        
        # 取得舊資料
        cursor.execute("SELECT * FROM traditional_medicines WHERE id = ?", (id_,))
        old_data_row = cursor.fetchone()
        if old_data_row is None:
            conn.close()
            return {"success": False, "message": "找不到藥物"}, 404
        old_data = dict(old_data_row)
        
        cursor.execute("UPDATE traditional_medicines SET name = ?, followup_interval = ? WHERE id = ?",
                      (name.strip(), interval_int, id_))
        table_name = "traditional_medicines"
        new_data = dict(old_data)
        new_data["name"] = name.strip()
        new_data["followup_interval"] = interval_int
    elif mtype == "生物製劑":
        if not first_apply_dose or not continue_apply_dose:
            conn.close()
            return {"success": False, "message": "請輸入申請針數"}, 400
        try:
            first_dose = int(first_apply_dose)
            continue_dose = int(continue_apply_dose)
        except ValueError:
            conn.close()
            return {"success": False, "message": "申請針數必須為數字"}, 400
        
        # 取得舊資料
        cursor.execute("SELECT * FROM biological_medicines WHERE id = ?", (id_,))
        old_data_row = cursor.fetchone()
        if old_data_row is None:
            conn.close()
            return {"success": False, "message": "找不到藥物"}, 404
        old_data = dict(old_data_row)
        
        cursor.execute("UPDATE biological_medicines SET name = ?, first_apply_dose = ?, continue_apply_dose = ? WHERE id = ?",
                      (name.strip(), first_dose, continue_dose, id_))
        table_name = "biological_medicines"
        new_data = dict(old_data)
        new_data["name"] = name.strip()
        new_data["first_apply_dose"] = first_dose
        new_data["continue_apply_dose"] = continue_dose

    conn.commit()
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="UPDATE",
        table_name=table_name,
        record_id=id_,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE {table_name} ...",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()

    logger.info(f"更新藥物: table={table_name}, id={id_}, name={name}")
    return {"success": True}


@app.route("/api/update/additional_medicine", methods=["POST"])
def api_update_additional_medicine():
    """更新額外藥物 API"""
    data = request.get_json()
    id_ = data.get("id")
    name = data.get("name")

    # 必填欄位驗證
    if not id_:
        return {"success": False, "message": "缺少藥物ID"}, 400
    if not name or not name.strip():
        return {"success": False, "message": "請輸入藥物名稱"}, 400

    conn = get_connection()
    cursor = conn.cursor()
    
    # 取得舊資料
    cursor.execute("SELECT * FROM additional_medicines WHERE id = ?", (id_,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到藥物"}, 404
    old_data = dict(old_data_row)
    
    cursor.execute("UPDATE additional_medicines SET name = ? WHERE id = ?", (name.strip(), id_))
    
    # 記錄審計日誌
    new_data = dict(old_data)
    new_data["name"] = name.strip()
    log_db_action(
        cursor,
        action="UPDATE",
        table_name="additional_medicines",
        record_id=id_,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE additional_medicines SET name='{name.strip()}' WHERE id={id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/delete/examination", methods=["DELETE"])
def api_delete_examination():
    """刪除檢查項目 API（軟刪除）"""
    data = request.get_json()
    id_ = data.get("id")

    conn = get_connection()
    cursor = conn.cursor()
    
    # 取得舊資料
    cursor.execute("SELECT * FROM examinations WHERE id = ?", (id_,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到檢查項目"}, 404
    old_data = dict(old_data_row)
    
    cursor.execute("UPDATE examinations SET disable = ? WHERE id = ?", (1, id_))
    
    # 記錄審計日誌
    new_data = dict(old_data)
    new_data["disable"] = 1
    log_db_action(
        cursor,
        action="UPDATE",
        table_name="examinations",
        record_id=id_,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE examinations SET disable=1 WHERE id={id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/delete/medicine", methods=["DELETE"])
def api_delete_medicine():
    """刪除藥物 API（軟刪除）"""
    data = request.get_json()
    id_ = data.get("id")
    type_ = data.get("type")

    # 類型驗證 - 白名單
    if type_ not in ("tradmedicines", "biomedicines", "additionalmedicines"):
        return {"success": False, "message": "無效的藥物類型"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    if type_ == "additionalmedicines":
        table_name = "additional_medicines"
    else:
        table_name = "traditional_medicines" if type_ == "tradmedicines" else "biological_medicines"
    
    # 取得舊資料
    cursor.execute(f"SELECT * FROM {table_name} WHERE id = ?", (id_,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到藥物"}, 404
    old_data = dict(old_data_row)

    if type_ == "tradmedicines":
        cursor.execute("UPDATE traditional_medicines SET disable = ? WHERE id = ?", (1, id_))
    elif type_ == "biomedicines":
        cursor.execute("UPDATE biological_medicines SET disable = ? WHERE id = ?", (1, id_))
    elif type_ == "additionalmedicines":
        cursor.execute("UPDATE additional_medicines SET disable = ? WHERE id = ?", (1, id_))
    
    # 記錄審計日誌
    new_data = dict(old_data)
    new_data["disable"] = 1
    log_db_action(
        cursor,
        action="UPDATE",
        table_name=table_name,
        record_id=id_,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE {table_name} SET disable=1 WHERE id={id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/update/examination_history", methods=["POST"])
def api_update_examination_history():
    """更新檢查歷史記錄 API"""
    data = request.form
    id_ = data.get("id")
    check_date = data.get("check_date")
    result = data.get("result")
    remark = data.get("remark")

    # 必填欄位驗證
    if not id_:
        return {"success": False, "message": "缺少記錄ID"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    # 取得舊資料
    cursor.execute("SELECT * FROM examination_record WHERE id = ?", (id_,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到記錄"}, 404
    old_data = dict(old_data_row)

    # 準備新資料
    new_data = dict(old_data)
    new_data["check_date"] = check_date if check_date else old_data["check_date"]
    new_data["result"] = result if result else old_data["result"]
    new_data["remark"] = remark if remark else old_data["remark"]

    # 執行更新
    cursor.execute("""
        UPDATE examination_record
        SET check_date = ?, result = ?, remark = ?
        WHERE id = ?
    """, (new_data["check_date"], new_data["result"], new_data["remark"], id_))

    conn.commit()

    # 記錄審計日誌
    log_db_action(
        cursor,
        action="UPDATE",
        table_name="examination_record",
        record_id=id_,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE examination_record WHERE id = {id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/delete/examination_history", methods=["DELETE"])
def api_delete_examination_history():
    """刪除檢查歷史記錄 API"""
    data = request.form
    id_ = data.get("id")

    # 驗證 ID 格式
    try:
        int(id_)
    except Exception:
        return {"success": False, "message": "無效的ID格式"}

    conn = get_connection()
    cursor = conn.cursor()

    # 取得舊資料
    cursor.execute("SELECT * FROM examination_record WHERE id = ?", (id_,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到記錄"}, 404
    old_data = dict(old_data_row)

    cursor.execute("DELETE FROM examination_record WHERE id = ?", (id_,))

    # 記錄審計日誌
    log_db_action(
        cursor,
        action="DELETE",
        table_name="examination_record",
        record_id=id_,
        old_data=old_data,
        new_data=None,
        sql_statement=f"DELETE FROM examination_record WHERE id = {id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/delete/patient", methods=["DELETE"])
def api_delete_patient():
    """刪除病患 API（連動刪除所有相關記錄）"""
    data = request.get_json()
    patient_id = data.get("id")

    if not patient_id:
        return {"success": False, "message": "缺少病患ID"}, 400

    conn = get_connection()
    cursor = conn.cursor()
    
    # 取得舊資料
    cursor.execute("SELECT * FROM patients WHERE id = ?", (patient_id,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到病患"}, 404
    old_data = dict(old_data_row)
    
    # 1. 刪除檢查記錄 (examination_record)
    cursor.execute("SELECT * FROM examination_record WHERE patient_id = ?", (patient_id,))
    exam_records = cursor.fetchall()
    for record in exam_records:
        record_data = dict(record)
        cursor.execute("DELETE FROM examination_record WHERE id = ?", (record_data["id"],))
        log_db_action(
            cursor,
            action="DELETE",
            table_name="examination_record",
            record_id=record_data["id"],
            old_data=record_data,
            new_data=None,
            sql_statement=f"DELETE FROM examination_record WHERE id = {record_data['id']}",
            operator="web",
            ip_address=flask_request.remote_addr
        )
    
    # 2. 刪除傳統用藥記錄 (traditional_medicine_record)
    cursor.execute("SELECT * FROM traditional_medicine_record WHERE patient_id = ?", (patient_id,))
    trad_records = cursor.fetchall()
    for record in trad_records:
        record_data = dict(record)
        cursor.execute("DELETE FROM traditional_medicine_record WHERE id = ?", (record_data["id"],))
        log_db_action(
            cursor,
            action="DELETE",
            table_name="traditional_medicine_record",
            record_id=record_data["id"],
            old_data=record_data,
            new_data=None,
            sql_statement=f"DELETE FROM traditional_medicine_record WHERE id = {record_data['id']}",
            operator="web",
            ip_address=flask_request.remote_addr
        )
    
    # 3. 刪除生物製劑記錄 (biological_medicine_record)
    cursor.execute("SELECT * FROM biological_medicine_record WHERE patient_id = ?", (patient_id,))
    bio_records = cursor.fetchall()
    for record in bio_records:
        record_data = dict(record)
        cursor.execute("DELETE FROM biological_medicine_record WHERE id = ?", (record_data["id"],))
        log_db_action(
            cursor,
            action="DELETE",
            table_name="biological_medicine_record",
            record_id=record_data["id"],
            old_data=record_data,
            new_data=None,
            sql_statement=f"DELETE FROM biological_medicine_record WHERE id = {record_data['id']}",
            operator="web",
            ip_address=flask_request.remote_addr
        )
    
    # 4. 刪除病患本身
    cursor.execute("DELETE FROM patients WHERE id = ?", (patient_id,))
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="DELETE",
        table_name="patients",
        record_id=patient_id,
        old_data=old_data,
        new_data=None,
        sql_statement=f"DELETE FROM patients WHERE id = {patient_id}",
        operator="web",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


@app.route("/api/delete/history", methods=["DELETE"])
def api_delete_history():
    """刪除用藥歷史記錄 API"""
    data = request.form
    id_ = data.get("id")

    # 驗證 ID 格式
    try:
        int(id_)
    except Exception:
        return {"success": False}

    type_ = data.get("type")

    conn = get_connection()
    cursor = conn.cursor()

    table_name = "traditional_medicine_record" if type_ != "biological" else "biological_medicine_record"
    
    # 取得舊資料
    cursor.execute(f"SELECT * FROM {table_name} WHERE id = ?", (id_,))
    old_data_row = cursor.fetchone()
    if old_data_row is None:
        conn.close()
        return {"success": False, "message": "找不到記錄"}, 404
    old_data = dict(old_data_row)

    if type_ == "biological":
        query = "DELETE FROM biological_medicine_record WHERE id = ?"
    else:
        query = "DELETE FROM traditional_medicine_record WHERE id = ?"

    cursor.execute(query, (id_,))
    
    # 記錄審計日誌
    log_db_action(
        cursor,
        action="DELETE",
        table_name=table_name,
        record_id=id_,
        old_data=old_data,
        new_data=None,
        sql_statement=f"DELETE FROM {table_name} WHERE id = {id_}",
        operator="api",
        ip_address=flask_request.remote_addr
    )
    conn.commit()
    conn.close()
    return {"success": True}


# ===========================================================================
# API 路由 - PASI 分數儲存
# ===========================================================================

@app.route("/api/pasi/save", methods=["POST"])
def api_pasi_save():
    """儲存 PASI 分數記錄"""
    from werkzeug.utils import secure_filename
    import os
    import uuid
    import json
    
    conn = get_connection()
    cursor = conn.cursor()
    
    # 先建立 PASI 記錄以取得 id
    pasi_score_val = request.form.get('pasi_score', 0, type=float)
    severity = request.form.get('severity', '')
    remark = request.form.get('remark', '')
    
    regions = ['head', 'upper', 'trunk', 'lower']
    record_data = {'pasi_score': pasi_score_val, 'severity': severity, 'remark': remark}
    
    for region in regions:
        record_data[f'erythema_{region}'] = request.form.get(f'erythema_{region}', 0, type=int)
        record_data[f'infiltrate_{region}'] = request.form.get(f'infiltrate_{region}', 0, type=int)
        record_data[f'desquamation_{region}'] = request.form.get(f'desquamation_{region}', 0, type=int)
        record_data[f'area_{region}'] = request.form.get(f'area_{region}', 0, type=int)
    
    # 先插入空白記錄取得 id
    cursor.execute("""
        INSERT INTO pasi_records (
            pasi_score, severity,
            erythema_head, infiltrate_head, desquamation_head, area_head,
            erythema_upper, infiltrate_upper, desquamation_upper, area_upper,
            erythema_trunk, infiltrate_trunk, desquamation_trunk, area_trunk,
            erythema_lower, infiltrate_lower, desquamation_lower, area_lower,
            image_path, remark
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        record_data['pasi_score'], record_data['severity'],
        record_data['erythema_head'], record_data['infiltrate_head'], record_data['desquamation_head'], record_data['area_head'],
        record_data['erythema_upper'], record_data['infiltrate_upper'], record_data['desquamation_upper'], record_data['area_upper'],
        record_data['erythema_trunk'], record_data['infiltrate_trunk'], record_data['desquamation_trunk'], record_data['area_trunk'],
        record_data['erythema_lower'], record_data['infiltrate_lower'], record_data['desquamation_lower'], record_data['area_lower'],
        None, record_data['remark']
    ))
    
    record_id = cursor.lastrowid
    
    # 處理多張圖片上傳 - 同一批放在同一資料夾
    image_files = request.files.getlist('images')
    image_paths = []
    
    if image_files:
        # 用 record_id 建立資料夾
        record_dir = f"pasi_record_{record_id}"
        upload_dir = paths.pasi_upload_dir(record_id)
        os.makedirs(upload_dir, exist_ok=True)
        
        for idx, image_file in enumerate(image_files):
            if image_file and image_file.filename:
                filename = secure_filename(image_file.filename)
                ext = filename.rsplit('.', 1)[-1] if '.' in filename else 'jpg'
                unique_filename = f"img_{idx + 1}.{ext}"
                file_path = os.path.join(upload_dir, unique_filename)
                image_file.save(file_path)
                image_paths.append(f"uploads/pasi/{record_dir}/{unique_filename}")
    
    # 更新記錄的 image_path
    image_path_json = json.dumps(image_paths) if image_paths else None
    if image_paths:
        cursor.execute("UPDATE pasi_records SET image_path = ? WHERE id = ?", (image_path_json, record_id))
    
    record_data['image_path'] = image_path_json
    record_data['id'] = record_id
    
    log_db_action(
        cursor, action="INSERT", table_name="pasi_records", record_id=record_id,
        old_data=None, new_data=record_data, sql_statement="INSERT INTO pasi_records ...",
        operator="web", ip_address=flask_request.remote_addr
    )
    
    conn.commit()
    conn.close()
    
    logger.info(f"PASI 記錄已儲存: id={record_id}, score={pasi_score_val}")
    return {"success": True, "id": record_id}


# ===========================================================================
# 文件管理功能
# ===========================================================================

# 設定上傳資料夾
UPLOAD_FOLDER = paths.documents_dir()
ALLOWED_EXTENSIONS = {'pdf'}  # 只允許 PDF
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB

os.makedirs(UPLOAD_FOLDER, exist_ok=True)


def allowed_file(filename):
    """檢查檔案副檔名是否允許"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def validate_pdf_content(file):
    """驗證檔案是否為真正的 PDF（檢查魔數和 MIME 類型）"""
    import mimetypes
    
    # 1. 檢查檔案副檔名
    ext = file.filename.rsplit('.', 1)[1].lower() if '.' in file.filename else ''
    if ext != 'pdf':
        return False, "檔案副檔名必須為 PDF"
    
    # 2. 檢查 MIME 類型
    mime_type = mimetypes.guess_type(file.filename)[0]
    if mime_type != 'application/pdf':
        return False, "檔案類型必須是 PDF"
    
    # 3. 檢查檔案魔數 (PDF 文件開頭為 %PDF)
    file.seek(0)
    header = file.read(5)
    file.seek(0)
    
    if not header.startswith(b'%PDF-'):
        return False, "檔案內容不是有效的 PDF 格式"
    
    return True, ""


def get_file_type(filename):
    """取得檔案類型"""
    ext = filename.rsplit('.', 1)[1].lower() if '.' in filename else ''
    if ext == 'pdf':
        return 'pdf'
    elif ext in ['doc', 'docx']:
        return 'word'
    elif ext in ['xls', 'xlsx']:
        return 'excel'
    elif ext in ['png', 'jpg', 'jpeg', 'gif']:
        return 'image'
    return 'other'


def get_mime_type(filename, file_type):
    """根據檔案類型與副檔名取得正確的 MIME 類型"""
    IMAGE_MIME_MAP = {
        'png': 'image/png',
        'jpg': 'image/jpeg',
        'jpeg': 'image/jpeg',
        'gif': 'image/gif',
        'webp': 'image/webp',
        'svg': 'image/svg+xml',
        'bmp': 'image/bmp',
    }
    
    if file_type == 'pdf':
        return 'application/pdf'
    
    if file_type == 'image':
        ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
        return IMAGE_MIME_MAP.get(ext, 'application/octet-stream')
    
    return 'application/octet-stream'


@app.route("/management/documents")
def management_documents():
    """文件管理頁面"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM documents ORDER BY created_at DESC")
    documents = cursor.fetchall()
    conn.close()
    return render_template("documents.html", documents=documents)


# ===========================================================================
# 系統設定頁面
# ===========================================================================

@app.route("/settings")
def settings():
    """系統設定頁面（版本、更新、備份）"""
    return render_template(
        "settings.html",
        current_version=version.current_version(),
        is_frozen=paths.is_frozen(),
        data_dir=paths.data_dir(),
        can_self_update=updater.can_self_update(),
        backups=backup.list_backups(),
        backup_stats=backup.backup_stats(),
    )


# ===========================================================================
# 版本管理 API
# ===========================================================================

@app.route("/api/check/update")
def api_check_update():
    """檢查是否有新版本"""
    result = version.check_for_update()
    return {
        "current": result["current"],
        "latest": result["latest"],
        "has_update": result["has_update"],
        "error": result["error"],
    }


@app.route("/api/apply/update", methods=["POST"])
def api_apply_update():
    """下載並安裝更新"""
    ok, msg = updater.perform_update()
    return {"success": ok, "message": msg}


# ===========================================================================
# 資料庫備份 API
# ===========================================================================

@app.route("/api/backup/create", methods=["POST"])
def api_create_backup():
    """立即建立一份資料庫備份"""
    path = backup.create_backup("manual")
    if not path:
        return {"success": False, "message": "建立備份失敗"}
    return {"success": True, "message": "備份已建立", "name": os.path.basename(path)}


@app.route("/api/backup/list")
def api_list_backups():
    """列出備份"""
    return {
        "backups": [
            {
                "name": b["name"],
                "reason": b["reason"],
                "created_at": b["created_at"].strftime("%Y-%m-%d %H:%M:%S"),
                "size": b["size"],
                "pinned": b["pinned"],
            }
            for b in backup.list_backups()
        ],
        "stats": backup.backup_stats(),
    }


@app.route("/api/backup/check")
def api_check_integrity():
    """檢查資料庫完整性"""
    result = backup.verify_integrity()
    return {"ok": result["ok"], "message": result["message"]}


@app.route("/api/backup/restore", methods=["POST"])
def api_restore_backup():
    """從備份還原資料庫"""
    data = request.get_json(silent=True) or {}
    name = data.get("name")
    if not name:
        return {"success": False, "message": "未指定備份檔名"}, 400

    # 僅允許還原 backups 資料夾內的檔案（防止路徑穿越）
    backup_dir = os.path.abspath(paths.backup_dir())
    target = os.path.abspath(os.path.join(backup_dir, os.path.basename(name)))
    if not target.startswith(backup_dir) or not os.path.exists(target):
        return {"success": False, "message": "找不到備份檔"}, 404

    ok, msg = backup.restore_backup(target)
    if ok:
        logger.info(f"已從備份還原: {name}")
    return {"success": ok, "message": msg}


@app.route("/api/upload/document", methods=["POST"])
def api_upload_document():
    """上傳文件 API"""
    if 'file' not in request.files:
        return {"success": False, "message": "沒有上傳檔案"}, 400
    
    file = request.files['file']
    
    if file.filename == '':
        return {"success": False, "message": "請選擇檔案"}, 400
    
    if not allowed_file(file.filename):
        return {"success": False, "message": "不允許的檔案類型"}, 400
    
    # 額外的 PDF 內容驗證（魔數檢查）
    is_valid_pdf, error_msg = validate_pdf_content(file)
    if not is_valid_pdf:
        return {"success": False, "message": error_msg}, 400
    
    # 檢查檔案大小
    file.seek(0, 2)  # 移到檔案結尾
    file_size = file.tell()
    file.seek(0)  # 重置指標
    
    if file_size > MAX_FILE_SIZE:
        return {"success": False, "message": "檔案大小超過 10MB 限制"}, 400
    
    original_name = file.filename
    stored_name = f"{uuid.uuid4().hex}_{original_name}"
    file_type = get_file_type(original_name)
    
    # 儲存檔案
    file_path = os.path.join(UPLOAD_FOLDER, stored_name)
    file.save(file_path)
    
    # 寫入資料庫
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO documents (original_name, stored_name, file_type, file_size)
        VALUES (?, ?, ?, ?)
    """, (original_name, stored_name, file_type, file_size))
    record_id = cursor.lastrowid
    
    log_db_action(
        cursor,
        action="INSERT",
        table_name="documents",
        record_id=record_id,
        old_data=None,
        new_data={"id": record_id, "original_name": original_name, "stored_name": stored_name, "file_type": file_type, "file_size": file_size},
        sql_statement=f"INSERT INTO documents (original_name, stored_name, file_type, file_size) VALUES ('{original_name}', '{stored_name}', '{file_type}', {file_size})",
        operator="web",
        ip_address=flask_request.remote_addr
    )
    
    conn.commit()
    conn.close()
    
    logger.info(f"文件上傳成功: id={record_id}, name={original_name}")
    return {"success": True, "id": record_id, "original_name": original_name, "file_type": file_type}


@app.route("/document/<int:doc_id>")
def view_document(doc_id):
    """預覽文件"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM documents WHERE id = ?", (doc_id,))
    doc = cursor.fetchone()
    conn.close()
    
    if doc is None:
        return "文件不存在", 404
    
    file_path = os.path.join(UPLOAD_FOLDER, doc["stored_name"])
    if not os.path.exists(file_path):
        return "檔案不存在", 404
    
    file_type = doc["file_type"]
    original_name = doc["original_name"]
    
    if file_type == 'pdf':
        # PDF 直接在瀏覽器顯示
        return send_file(file_path, mimetype='application/pdf', as_attachment=False, download_name=original_name)
    elif file_type == 'image':
        # 圖片直接顯示
        return send_file(file_path, mimetype=get_mime_type(doc["stored_name"], file_type))
    else:
        # Word/Excel 需要下載（因為無法直接內嵌）
        return send_file(file_path, as_attachment=True, download_name=original_name)


@app.route("/document/<int:doc_id>/raw")
def document_raw(doc_id):
    """取得文件原始資料（用於前端轉換）"""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM documents WHERE id = ?", (doc_id,))
    doc = cursor.fetchone()
    conn.close()
    
    if doc is None:
        return {"success": False, "message": "文件不存在"}, 404
    
    file_path = os.path.join(UPLOAD_FOLDER, doc["stored_name"])
    if not os.path.exists(file_path):
        return {"success": False, "message": "檔案不存在"}, 404
    
    return send_file(file_path, as_attachment=False)


@app.route("/api/delete/document/<int:doc_id>", methods=["DELETE"])
def api_delete_document(doc_id):
    """刪除文件 API"""
    conn = get_connection()
    cursor = conn.cursor()
    
    # 取得檔案資訊
    cursor.execute("SELECT * FROM documents WHERE id = ?", (doc_id,))
    doc = cursor.fetchone()
    
    if doc is None:
        conn.close()
        return {"success": False, "message": "找不到文件"}, 404
    
    old_data = dict(doc)
    
    # 刪除實體檔案
    file_path = os.path.join(UPLOAD_FOLDER, doc["stored_name"])
    if os.path.exists(file_path):
        os.remove(file_path)
    
    # 刪除資料庫記錄
    cursor.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
    
    log_db_action(
        cursor,
        action="DELETE",
        table_name="documents",
        record_id=doc_id,
        old_data=old_data,
        new_data=None,
        sql_statement=f"DELETE FROM documents WHERE id = {doc_id}",
        operator="web",
        ip_address=flask_request.remote_addr
    )
    
    conn.commit()
    conn.close()
    
    logger.info(f"文件刪除成功: id={doc_id}, name={old_data['original_name']}")
    return {"success": True}


# ===========================================================================
# API 路由 - 聯絡人 CRUD
# ===========================================================================

@app.route("/api/contact", methods=["POST"])
def api_add_contact():
    """新增聯絡人 API"""
    patient_id = request.form.get("patient_id")
    relationship = request.form.get("relationship")
    name = request.form.get("name")
    phone = request.form.get("phone")

    # 必填欄位驗證
    if not patient_id:
        return {"success": False, "message": "缺少病患 ID"}, 400
    if not relationship or relationship.strip() == "":
        return {"success": False, "message": "請選擇與病人的關係"}, 400
    if not name or not name.strip():
        return {"success": False, "message": "請輸入聯絡人姓名"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    # 檢查病患是否存在
    cursor.execute("SELECT id FROM patients WHERE id = ?", (patient_id,))
    if cursor.fetchone() is None:
        conn.close()
        return {"success": False, "message": "病人不存在"}, 404

    # 檢查病患是否為隱藏狀態
    cursor.execute("SELECT status FROM patients WHERE id = ?", (patient_id,))
    status_row = cursor.fetchone()
    if status_row and status_row["status"] == "隱藏":
        conn.close()
        return {"success": False, "message": "此病患已隱藏，無法新增聯絡人"}, 403

    cursor.execute("""
        INSERT INTO patient_contacts (patient_id, relationship, name, phone)
        VALUES (?, ?, ?, ?)
    """, (patient_id, relationship.strip(), name.strip(), phone.strip() if phone else ""))
    record_id = cursor.lastrowid

    new_data = {
        "id": record_id,
        "patient_id": int(patient_id),
        "relationship": relationship.strip(),
        "name": name.strip(),
        "phone": phone.strip() if phone else ""
    }
    log_db_action(
        cursor,
        action="INSERT",
        table_name="patient_contacts",
        record_id=record_id,
        old_data=None,
        new_data=new_data,
        sql_statement=f"INSERT INTO patient_contacts (patient_id, relationship, name, phone) VALUES ({patient_id}, '{relationship.strip()}', '{name.strip()}', '{phone.strip() if phone else ''}')",
        operator="web",
        ip_address=flask_request.remote_addr
    )

    conn.commit()
    conn.close()

    logger.info(f"新增聯絡人: id={record_id}, patient_id={patient_id}, name={name}")
    return {"success": True}


@app.route("/api/contact/<int:contact_id>", methods=["POST"])
def api_update_contact(contact_id):
    """編輯聯絡人 API"""
    relationship = request.form.get("relationship")
    name = request.form.get("name")
    phone = request.form.get("phone")

    # 必填欄位驗證
    if not relationship or relationship.strip() == "":
        return {"success": False, "message": "請選擇與病人的關係"}, 400
    if not name or not name.strip():
        return {"success": False, "message": "請輸入聯絡人姓名"}, 400

    conn = get_connection()
    cursor = conn.cursor()

    # 取得舊資料
    cursor.execute("SELECT * FROM patient_contacts WHERE id = ?", (contact_id,))
    old_contact = cursor.fetchone()
    if old_contact is None:
        conn.close()
        return {"success": False, "message": "找不到該聯絡人"}, 404

    old_data = dict(old_contact)

    cursor.execute("""
        UPDATE patient_contacts
        SET relationship = ?, name = ?, phone = ?
        WHERE id = ?
    """, (relationship.strip(), name.strip(), phone.strip() if phone else "", contact_id))

    new_data = {
        "id": contact_id,
        "patient_id": old_data["patient_id"],
        "relationship": relationship.strip(),
        "name": name.strip(),
        "phone": phone.strip() if phone else ""
    }
    log_db_action(
        cursor,
        action="UPDATE",
        table_name="patient_contacts",
        record_id=contact_id,
        old_data=old_data,
        new_data=new_data,
        sql_statement=f"UPDATE patient_contacts SET relationship='{relationship.strip()}', name='{name.strip()}', phone='{phone.strip() if phone else ''}' WHERE id={contact_id}",
        operator="web",
        ip_address=flask_request.remote_addr
    )

    conn.commit()
    conn.close()

    logger.info(f"更新聯絡人: id={contact_id}, name={name}")
    return {"success": True}


@app.route("/api/contact/<int:contact_id>", methods=["DELETE"])
def api_delete_contact(contact_id):
    """刪除聯絡人 API"""
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM patient_contacts WHERE id = ?", (contact_id,))
    old_contact = cursor.fetchone()
    if old_contact is None:
        conn.close()
        return {"success": False, "message": "找不到該聯絡人"}, 404

    old_data = dict(old_contact)
    cursor.execute("DELETE FROM patient_contacts WHERE id = ?", (contact_id,))

    log_db_action(
        cursor,
        action="DELETE",
        table_name="patient_contacts",
        record_id=contact_id,
        old_data=old_data,
        new_data=None,
        sql_statement=f"DELETE FROM patient_contacts WHERE id = {contact_id}",
        operator="web",
        ip_address=flask_request.remote_addr
    )

    conn.commit()
    conn.close()

    logger.info(f"刪除聯絡人: id={contact_id}, name={old_data['name']}")
    return {"success": True}


# ===========================================================================
# 程式啟動
# ===========================================================================

def _open_browser_after(delay=1.5):
    """啟動後自動開啟瀏覽器（僅打包模式，避免干擾開發者）"""
    if not paths.is_frozen():
        return
    if os.environ.get("PMS_NO_BROWSER", "").lower() in ("1", "true", "yes"):
        return

    import threading
    import webbrowser

    def _open():
        time.sleep(delay)
        host = os.environ.get("PMS_HOST", "127.0.0.1")
        port = os.environ.get("PMS_PORT", "5000")
        try:
            webbrowser.open(f"http://{host}:{port}")
        except Exception:
            pass

    threading.Thread(target=_open, daemon=True).start()


def main():
    """程式進入點（供 pyproject.toml 的 [project.scripts] 使用）

    環境變數：
      PMS_HOST       監聽位址（預設 127.0.0.1，僅本機可存取）
      PMS_PORT       監聽埠號（預設 5000）
      PMS_DEBUG      設為 1 開啟除錯模式（預設關閉）
      PMS_NO_BROWSER 設為 1 不自動開啟瀏覽器
    """
    host = os.environ.get("PMS_HOST", "127.0.0.1")
    port = int(os.environ.get("PMS_PORT", "5000"))
    debug = os.environ.get("PMS_DEBUG", "").lower() in ("1", "true", "yes")

    logger.info(f"啟動 {paths.APP_TITLE} - 資料夾: {paths.data_dir()}")

    print("=" * 52)
    print(f"  {paths.APP_TITLE}  v{version.current_version()}")
    print("=" * 52)
    print(f"  網址      : http://{host}:{port}")
    print(f"  資料位置  : {paths.data_dir()}")
    print(f"  日誌檔    : {os.path.join(paths.log_dir(), 'app.log')}")
    print("-" * 52)
    print("  請勿關閉此視窗，關閉將會停止服務")
    print("  停止服務 : 在此視窗按 Ctrl+C")
    print("=" * 52)
    print()

    _open_browser_after()
    try:
        app.run(host=host, port=port, debug=debug)
    except KeyboardInterrupt:
        print()
        print("服務已停止")
        logger.info("服務已停止（使用者中斷）")


if __name__ == "__main__":
    main()
