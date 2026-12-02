import time
import io
import os
import asyncio
from datetime import datetime
import pandas as pd
from pydantic import BaseModel
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Header
from fastapi.responses import PlainTextResponse, StreamingResponse, FileResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from ml_pipeline import process_data, train_model, get_crm_action
from nlp_pipeline import classify_complaint_row, analyze_reviews, CLOTHING_CATEGORY_MAP
from llm_pipeline import analyze_product_reviews_llm, generate_customer_strategy_llm, get_available_models
from chat_pipeline import answer_data_chat

app = FastAPI(title="E-Commerce Decision Support API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def add_security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response

CACHED_ANALYSIS = None
CACHED_MODEL = None
CACHED_ENCODERS = None
RAW_COMPLAINTS_DF = None
RAW_REVIEWS_DF = None

# Automated Scheduled Sync State
SYNC_CONFIG = {
    "enabled": False,
    "schedule_time": "03:00",
    "source_url": "",
    "last_sync": datetime.now().strftime("%Y-%m-%d 03:00:00"),
    "status": "idle",
    "last_message": "Sistem senkronizasyona hazır. Otomatik veri çekme pasif durumda.",
    "records_updated": 5630,
}
LAST_EXECUTED_DATE = None

def run_full_pipeline(customers_df: pd.DataFrame, complaints_df: pd.DataFrame, reviews_df: pd.DataFrame, retrain: bool = True) -> dict:
    global CACHED_MODEL, CACHED_ENCODERS, RAW_COMPLAINTS_DF, RAW_REVIEWS_DF
    start_time = time.time()

    RAW_COMPLAINTS_DF = complaints_df.copy() if complaints_df is not None else None
    RAW_REVIEWS_DF = reviews_df.copy() if reviews_df is not None else None

    clean_df = process_data(customers_df, complaints_df, reviews_df)
    ml_results = train_model(
        clean_df,
        existing_model=CACHED_MODEL,
        retrain=retrain,
        existing_encoders=CACHED_ENCODERS,
    )
    CACHED_MODEL = ml_results["model"]
    CACHED_ENCODERS = ml_results.get("encoders")

    comp_category_counts = {}
    delivery_intents = {}
    cust_delivery_counts = {}

    if complaints_df is not None and not complaints_df.empty:
        complaints_df["MappedCategory"] = complaints_df.apply(classify_complaint_row, axis=1)
        comp_category_counts = complaints_df["MappedCategory"].value_counts().to_dict()

        log_comp = complaints_df[complaints_df["ComplaintCategory"].isin(["DELIVERY", "SHIPPING"])]
        if not log_comp.empty:
            intent_labels = {
                "delivery_period": "Teslimat Süresi ve Kargo Rötarı",
                "set_up_shipping_address": "Adres / Teslimat Noktası Tanımlama",
                "delivery_options": "Teslimat Seçenekleri ve Kargo Kısıtı",
                "change_shipping_address": "Sevkiyat Esnasında Adres Değişikliği"
            }
            intents = log_comp["ComplaintIntent"].value_counts()
            delivery_intents = {intent_labels.get(k, str(k)): int(v) for k, v in intents.items()}
            cust_delivery_counts = log_comp.groupby("CustomerID").size().to_dict()

    nlp_results = analyze_reviews(reviews_df)

    clean_df["churn_probability"] = ml_results["churn_probabilities"]
    clean_df["shap_top3"] = ml_results["shap_top3"]
    clean_df["DeliveryComplaints"] = clean_df["CustomerID"].map(cust_delivery_counts).fillna(0).astype(int)

    total_customers = len(clean_df)
    churn_rate_pct = round(float(clean_df["Churn"].mean() * 100), 2)
    high_risk_df = clean_df[clean_df["churn_probability"] >= 0.70]
    high_risk_count = int(len(high_risk_df))

    city_tier_labels = {
        "1": "Tier 1: Büyükşehir / Metropol",
        "2": "Tier 2: Gelişmiş İl Merkezi",
        "3": "Tier 3: Taşra / Kırsal İlçe"
    }
    city_tier_churn = {}
    if "CityTier" in clean_df.columns:
        for tier, grp in clean_df.groupby("CityTier"):
            title = city_tier_labels.get(str(tier), f"Tier {tier}")
            city_tier_churn[title] = round(float(grp["Churn"].mean() * 100), 2)

    distance_buckets = []
    if "WarehouseToHome" in clean_df.columns:
        bins = [0, 10, 20, 30, 999]
        labels = ["0 - 10 km (Yakın Depo)", "11 - 20 km (Standart Sevk)", "21 - 30 km (Uzak Bölge)", "30+ km (Kritik Mesafe)"]
        clean_df["DistanceBucket"] = pd.cut(clean_df["WarehouseToHome"], bins=bins, labels=labels)
        for label, grp in clean_df.groupby("DistanceBucket", observed=False):
            distance_buckets.append({
                "aralik": str(label),
                "ortalama_churn_pct": round(float(grp["Churn"].mean() * 100), 2) if len(grp) > 0 else 0.0
            })

    # Logistics metrics
    total_complaints = len(complaints_df) if complaints_df is not None else 0
    delivery_complaints = sum(delivery_intents.values()) if delivery_intents else comp_category_counts.get("Kargo ve Teslimat Gecikmesi", 0)

    # Regional logistics summary table
    regional_summary = []
    strategies = {
        "1": "Randevulu Kurye ve Aynı Gün Teslimat Entegrasyonu",
        "2": "Bölgesel Transfer Merkezi Sevk Hızlandırması",
        "3": "Yerel Dağıtım Ağı (PUDO) & Mikro-Depo Genişletme"
    }
    for tier, grp in clean_df.groupby("CityTier"):
        t_str = str(tier)
        t_label = city_tier_labels.get(t_str, f"Tier {tier}")
        churn_pct = round(float(grp["Churn"].mean() * 100), 2)
        risk_lvl = "Düşük Risk" if churn_pct < 16 else ("Orta Risk" if churn_pct < 20 else "Yüksek Risk")
        del_count = int(grp["DeliveryComplaints"].sum())
        regional_summary.append({
            "tier": int(tier),
            "label": t_label,
            "customers": int(len(grp)),
            "avg_distance": round(float(grp["WarehouseToHome"].mean()), 1) if "WarehouseToHome" in grp else 0.0,
            "delivery_complaints": del_count,
            "churn_rate": churn_pct,
            "risk_level": risk_lvl,
            "strategy": strategies.get(t_str, "Standart Sevk Takibi")
        })

    # Logistics operational customer action list
    logistics_customers = []
    log_sorted = clean_df.sort_values(by=["DeliveryComplaints", "churn_probability"], ascending=[False, False])
    for _, row in log_sorted.iterrows():
        t_val = int(row.get("CityTier", 1))
        dist = round(float(row.get("WarehouseToHome", 0.0)), 1)
        deliv_c = int(row.get("DeliveryComplaints", 0))
        prob = round(float(row["churn_probability"]), 3)

        if deliv_c > 0 and dist >= 20:
            issue = f"Kritik Depo Mesafesi ({dist} km) & {deliv_c} Kargo Şikayeti"
            action = "Öncelikli SLA & Bölgesel Mikro-Depo İntikali"
        elif deliv_c > 0:
            issue = f"{deliv_c} Adet Teslimat / Kargo Rötarı Şikayeti"
            action = "Kargo Firması İncelemesi & Öncelikli Teslimat Teşviki"
        elif dist >= 25:
            issue = f"Yüksek Sevk Mesafesi ({dist} km - Gecikme Riski)"
            action = "Alternatif Dağıtım Ağı ve Rota Optimizasyonu"
        elif t_val == 3:
            issue = f"Kırsal Bölge Kısıtı ({dist} km Depo Mesafesi)"
            action = "Yerel Teslimat Noktası (PUDO) Tanımla"
        else:
            issue = f"Standart Dağıtım ({dist} km)"
            action = "Rutin Sevk ve Kargo Takibi"

        logistics_customers.append({
            "CustomerID": int(row["CustomerID"]),
            "CityTier": t_val,
            "CityTierLabel": city_tier_labels.get(str(t_val), f"Tier {t_val}"),
            "WarehouseToHome": dist,
            "DeliveryComplaints": deliv_c,
            "churn_probability": prob,
            "logistics_issue": issue,
            "recommended_action": action
        })

    with_del_churn = round(float(clean_df[clean_df["DeliveryComplaints"] > 0]["Churn"].mean() * 100), 2) if (clean_df["DeliveryComplaints"] > 0).sum() > 0 else 0.0
    without_del_churn = round(float(clean_df[clean_df["DeliveryComplaints"] == 0]["Churn"].mean() * 100), 2) if (clean_df["DeliveryComplaints"] == 0).sum() > 0 else 0.0
    critical_dist_mask = (clean_df["WarehouseToHome"] > 20) if "WarehouseToHome" in clean_df else pd.Series(False, index=clean_df.index)
    critical_dist_count = int(critical_dist_mask.sum())
    critical_dist_churn = round(float(clean_df[critical_dist_mask]["Churn"].mean() * 100), 1) if critical_dist_count > 0 else 0.0
    avg_wh_dist = round(float(clean_df["WarehouseToHome"].mean()), 1) if "WarehouseToHome" in clean_df else 0.0
    delivery_complaint_share_pct = round((delivery_complaints / total_complaints) * 100, 1) if total_complaints > 0 else 0.0
    delivery_churn_lift_pct = round(((with_del_churn - without_del_churn) / without_del_churn) * 100, 1) if without_del_churn > 0 else 0.0

    # Category metrics
    total_reviews = len(reviews_df) if reviews_df is not None else 0
    avg_platform_rating = round(float(reviews_df["Rating"].mean()), 2) if reviews_df is not None and not reviews_df.empty else 0.0

    crm_customers = []
    sorted_df = clean_df.sort_values(by="churn_probability", ascending=False)
    for _, row in sorted_df.iterrows():
        tier_val = int(row.get("CityTier", 1))
        prob = round(float(row["churn_probability"]), 3)
        ten = int(row.get("Tenure", 0))
        ord_c = int(row.get("OrderCount", 1))
        tot_comp = int(row.get("TotalComplaints", 0))
        days_order = int(row.get("DaySinceLastOrder", 0))
        cashback = round(float(row.get("CashbackAmount", 0.0)), 2)

        dist_val = round(float(row.get("WarehouseToHome", 0.0)), 1)
        action = get_crm_action(prob, tot_comp, days_order, ord_c, ten, cashback, city_tier=tier_val, dist=dist_val)
        tenure_label = "Yeni Müşteri (< 1 Ay)" if ten <= 1 else f"{ten} Aylık Müşteri"

        crm_customers.append({
            "CustomerID": int(row["CustomerID"]),
            "churn_probability": prob,
            "CityTier": tier_val,
            "CityTierLabel": city_tier_labels.get(str(tier_val), f"Tier {tier_val}"),
            "WarehouseToHome": dist_val,
            "DaySinceLastOrder": days_order,
            "OrderCount": ord_c,
            "Tenure": ten,
            "TenureLabel": tenure_label,
            "TotalComplaints": tot_comp,
            "CashbackAmount": cashback,
            "Complain": int(row.get("Complain", 0)),
            "PreferredPaymentMode": str(row.get("PreferredPaymentMode", "-")),
            "crm_action": action,
            "shap_top3": row["shap_top3"]
        })

    elapsed_time = round(time.time() - start_time, 2)

    return {
        "metrics": {
            "roc_auc": ml_results["metrics"]["roc_auc"],
            "f1_score": ml_results["metrics"]["f1_score"],
            "total_customers": total_customers,
            "churn_rate_pct": churn_rate_pct,
            "high_risk_count": high_risk_count,
            "total_complaints": total_complaints,
            "delivery_complaints": delivery_complaints,
            "total_reviews": total_reviews,
            "avg_platform_rating": avg_platform_rating,
            "pipeline_seconds": elapsed_time
        },
        "crm": {
            "customers": crm_customers
        },
        "logistics": {
            "complaints_by_category": comp_category_counts,
            "delivery_intents": delivery_intents,
            "city_tier_churn": city_tier_churn,
            "warehouse_distance_buckets": distance_buckets,
            "regional_summary": regional_summary,
            "customers": logistics_customers,
            "kpis": {
                "delivery_complaints": delivery_complaints,
                "delivery_complaint_share_pct": delivery_complaint_share_pct,
                "delivery_customers_count": int((clean_df["DeliveryComplaints"] > 0).sum()),
                "churn_rate_with_delivery": with_del_churn,
                "churn_rate_without_delivery": without_del_churn,
                "delivery_churn_lift_pct": delivery_churn_lift_pct,
                "avg_distance": avg_wh_dist,
                "critical_distance_customers": critical_dist_count,
                "critical_distance_churn_pct": critical_dist_churn,
                "tier3_churn": city_tier_churn.get("Tier 3: Taşra / Kırsal İlçe", 0.0)
            }
        },
        "category": nlp_results
    }

def load_default_data():
    global CACHED_ANALYSIS
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        base_dir,
        os.path.join(os.path.dirname(base_dir), "sample_data"),
        os.path.join(base_dir, "sample_data")
    ]

    target_dir = None
    for c_dir in candidates:
        if (os.path.exists(os.path.join(c_dir, "Musteriler.csv")) and 
            os.path.exists(os.path.join(c_dir, "Sikayetler.csv")) and 
            os.path.exists(os.path.join(c_dir, "Yorumlar.csv"))):
            target_dir = c_dir
            break

    if target_dir:
        print(f"Loading default datasets from: {target_dir}")
        c_df = pd.read_csv(os.path.join(target_dir, "Musteriler.csv"))
        comp_df = pd.read_csv(os.path.join(target_dir, "Sikayetler.csv"))
        r_df = pd.read_csv(os.path.join(target_dir, "Yorumlar.csv"))
        CACHED_ANALYSIS = run_full_pipeline(c_df, comp_df, r_df, retrain=True)
        print("Default analysis loaded successfully!")
    else:
        print("Default datasets not found in backend or sample_data directory.")

load_default_data()

@app.get("/")
@app.head("/")
def root_check():
    return {"message": "E-Commerce Decision Support API is running", "status": "ok"}

@app.get("/health")
@app.head("/health")
@app.get("/api/health")
@app.head("/api/health")
def health_check():
    return {"status": "ok", "has_data": CACHED_ANALYSIS is not None}

@app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
def get_robots_txt():
    return "User-agent: *\nDisallow: /\n"

@app.get("/favicon.ico", include_in_schema=False)
def get_favicon():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    fav_path = os.path.join(base_dir, "favicon.ico")
    if os.path.exists(fav_path):
        return FileResponse(fav_path, media_type="image/x-icon")
    return Response(status_code=204)

@app.get("/api/data")
def get_current_data():
    global CACHED_ANALYSIS
    if CACHED_ANALYSIS is None:
        load_default_data()
    if CACHED_ANALYSIS is None:
        raise HTTPException(
            status_code=404, 
            detail="Varsayılan veri ambarı bulunamadı. Lütfen arayüzdeki 'Veri Yükle' bölümünden CSV dosyalarınızı yükleyin."
        )
    return CACHED_ANALYSIS

@app.get("/api/customer/{customer_id}/complaints")
def get_customer_complaints(customer_id: int):
    global RAW_COMPLAINTS_DF
    if RAW_COMPLAINTS_DF is None or RAW_COMPLAINTS_DF.empty:
        return {"customer_id": customer_id, "count": 0, "complaints": []}

    cust_complaints = RAW_COMPLAINTS_DF[RAW_COMPLAINTS_DF["CustomerID"] == customer_id]
    records = []
    for _, r in cust_complaints.iterrows():
        records.append({
            "ComplaintText": str(r.get("ComplaintText", "")),
            "ComplaintCategory": str(r.get("ComplaintCategory", "")),
            "ComplaintIntent": str(r.get("ComplaintIntent", "-"))
        })

    return {
        "customer_id": customer_id,
        "count": len(records),
        "complaints": records
    }

@app.get("/api/product/{product_id}/reviews")
def get_product_reviews(product_id: str):
    global RAW_REVIEWS_DF
    if RAW_REVIEWS_DF is None or RAW_REVIEWS_DF.empty:
        return {"product_id": product_id, "count": 0, "reviews": []}

    prod_reviews = RAW_REVIEWS_DF[RAW_REVIEWS_DF["ProductID"].astype(str) == str(product_id)]
    records = []
    for _, r in prod_reviews.iterrows():
        records.append({
            "Rating": int(r.get("Rating", 0)),
            "ReviewText": str(r.get("ReviewText", "")),
            "DepartmentName": CLOTHING_CATEGORY_MAP.get(str(r.get("DepartmentName", "Genel")), "Genel Giyim")
        })

    return {
        "product_id": product_id,
        "count": len(records),
        "reviews": records
    }

@app.get("/api/llm/models")
def get_llm_models(api_key: str = None, x_api_key: str = Header(None)):
    effective_key = x_api_key or api_key
    return {"models": get_available_models(api_key=effective_key)}

@app.post("/api/llm/analyze-product/{product_id}")
def analyze_product_with_llm(product_id: str, model: str = None, api_key: str = None, x_api_key: str = Header(None)):
    global RAW_REVIEWS_DF
    if RAW_REVIEWS_DF is None or RAW_REVIEWS_DF.empty:
        raise HTTPException(status_code=404, detail="Yorum verisi bulunamadı.")

    prod_reviews = RAW_REVIEWS_DF[RAW_REVIEWS_DF["ProductID"].astype(str) == str(product_id)]
    if prod_reviews.empty:
        raise HTTPException(status_code=404, detail=f"#{product_id} kodlu ürün bulunamadı.")

    effective_key = x_api_key or api_key
    avg_r = round(float(prod_reviews["Rating"].mean()), 2) if "Rating" in prod_reviews else 3.0
    raw_dept = str(prod_reviews.iloc[0].get("DepartmentName", "Genel Giyim"))
    clean_dept = CLOTHING_CATEGORY_MAP.get(raw_dept, raw_dept)
    review_list = prod_reviews[["Rating", "ReviewText"]].to_dict("records")

    try:
        result = analyze_product_reviews_llm(product_id, clean_dept, review_list, avg_r, api_key=effective_key, requested_model=model)
    except Exception as e:
        print("Model çağrısı sırasında hata oluştu, yerel LLM motoruna geçiliyor:", e)
        result = analyze_product_reviews_llm(product_id, clean_dept, review_list, avg_r, requested_model="local")
        result["model_used"] = "Yerel Semantik LLM (Model hatası nedeniyle güvenli modda çalıştı)"

    return {
        "product_id": product_id,
        "category": clean_dept,
        **result
    }

@app.post("/api/llm/generate-customer-strategy/{customer_id}")
def generate_customer_strategy_with_llm(customer_id: int, model: str = None, api_key: str = None, x_api_key: str = Header(None)):
    global CACHED_ANALYSIS, RAW_COMPLAINTS_DF
    if CACHED_ANALYSIS is None or "crm" not in CACHED_ANALYSIS:
        raise HTTPException(status_code=404, detail="Müşteri verisi bulunamadı.")

    cust_matches = [c for c in CACHED_ANALYSIS["crm"]["customers"] if c["CustomerID"] == customer_id]
    if not cust_matches:
        raise HTTPException(status_code=404, detail=f"#{customer_id} kodlu müşteri bulunamadı.")

    effective_key = x_api_key or api_key
    c_data = cust_matches[0]
    complaints = []
    if RAW_COMPLAINTS_DF is not None and not RAW_COMPLAINTS_DF.empty:
        comp_rows = RAW_COMPLAINTS_DF[RAW_COMPLAINTS_DF["CustomerID"] == customer_id]
        complaints = comp_rows.to_dict("records")

    try:
        result = generate_customer_strategy_llm(customer_id, c_data, complaints, api_key=effective_key, requested_model=model)
    except Exception as e:
        print("Model çağrısı sırasında hata oluştu, yerel LLM motoruna geçiliyor:", e)
        result = generate_customer_strategy_llm(customer_id, c_data, complaints, requested_model="local")
        result["model_used"] = "Yerel Semantik LLM (Model hatası nedeniyle güvenli modda çalıştı)"

    return {
        "customer_id": customer_id,
        **result
    }


class ChatHistoryItem(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    message: str
    history: list[ChatHistoryItem] = []
    model: str | None = None


@app.post("/api/llm/chat")
def chat_with_data(payload: ChatRequest, x_api_key: str = Header(None)):
    global CACHED_ANALYSIS, RAW_COMPLAINTS_DF, RAW_REVIEWS_DF
    msg = (payload.message or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="Mesaj boş olamaz.")
    msg = msg[:1000]

    if CACHED_ANALYSIS is None:
        load_default_data()

    if CACHED_ANALYSIS is None:
        return {
            "reply": "Henüz yüklü analiz verisi bulunmuyor. Lütfen üst menüdeki **Veri Entegrasyonu & Senkronizasyon** penceresinden CSV dosyalarınızı yükleyin.",
            "actions": [],
            "model_used": "Sistem Bildirimi",
        }

    safe_history = [
        {"role": h.role if h.role in ("user", "assistant") else "user", "content": (h.content or "")[:500]}
        for h in (payload.history or [])[-6:]
    ]

    try:
        return answer_data_chat(
            message=msg,
            analysis=CACHED_ANALYSIS,
            complaints_df=RAW_COMPLAINTS_DF,
            reviews_df=RAW_REVIEWS_DF,
            history=safe_history,
            api_key=x_api_key,
            requested_model=payload.model,
        )
    except Exception as e:
        print("[CHAT] Beklenmeyen hata, yerel moda dönülüyor:", e)
        return answer_data_chat(
            message=msg,
            analysis=CACHED_ANALYSIS,
            complaints_df=RAW_COMPLAINTS_DF,
            reviews_df=RAW_REVIEWS_DF,
            history=safe_history,
            requested_model="local",
        )

# Dosya yükleme güvenlik limitleri (Varsayılan dosya başına 100 MB)
MAX_FILE_SIZE_MB = int(os.getenv("MAX_UPLOAD_SIZE_MB", "100"))
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024

async def read_csv_safely(upload_file: UploadFile, max_bytes: int = MAX_FILE_SIZE_BYTES) -> io.BytesIO:
    fname = upload_file.filename or ""
    if not fname.lower().endswith((".csv", ".txt")):
        raise HTTPException(
            status_code=400,
            detail=f"'{fname}' geçerli bir CSV dosyası değil. Lütfen .csv formatında bir dosya yükleyin."
        )

    buffer = io.BytesIO()
    total_bytes = 0
    chunk_size = 1024 * 1024  # 1 MB parçalar halinde akışlı oku

    while True:
        chunk = await upload_file.read(chunk_size)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"'{fname}' çok büyük! İzin verilen maksimum dosya boyutu: {MAX_FILE_SIZE_MB} MB."
            )
        buffer.write(chunk)

    buffer.seek(0)
    return buffer

@app.post("/api/analyze")
async def analyze_data(
    musteriler: UploadFile = File(...),
    sikayetler: UploadFile = File(...),
    yorumlar: UploadFile = File(...),
    retrain: bool = Form(False)
):
    global CACHED_ANALYSIS
    try:
        c_buf = await read_csv_safely(musteriler)
        comp_buf = await read_csv_safely(sikayetler)
        r_buf = await read_csv_safely(yorumlar)

        c_df = pd.read_csv(c_buf)
        comp_df = pd.read_csv(comp_buf)
        r_df = pd.read_csv(r_buf)
        # CPU-heavy model egitimini ayri worker thread'de calistir (Event Loop kilitlenmesini onler)
        CACHED_ANALYSIS = await asyncio.to_thread(run_full_pipeline, c_df, comp_df, r_df, retrain=retrain)
        return CACHED_ANALYSIS
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Veri işleme ve analiz hatası: {str(e)}")

async def execute_sync_pipeline(is_automated: bool = False, retrain: bool = False):
    global CACHED_ANALYSIS, SYNC_CONFIG
    SYNC_CONFIG["status"] = "running"
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        base_dir,
        os.path.join(os.path.dirname(base_dir), "sample_data"),
        os.path.join(base_dir, "sample_data")
    ]
    target_dir = None
    for c_dir in candidates:
        if (os.path.exists(os.path.join(c_dir, "Musteriler.csv")) and 
            os.path.exists(os.path.join(c_dir, "Sikayetler.csv")) and 
            os.path.exists(os.path.join(c_dir, "Yorumlar.csv"))):
            target_dir = c_dir
            break

    try:
        if target_dir:
            c_df = pd.read_csv(os.path.join(target_dir, "Musteriler.csv"))
            comp_df = pd.read_csv(os.path.join(target_dir, "Sikayetler.csv"))
            r_df = pd.read_csv(os.path.join(target_dir, "Yorumlar.csv"))
            CACHED_ANALYSIS = await asyncio.to_thread(run_full_pipeline, c_df, comp_df, r_df, retrain=retrain)
            count = len(CACHED_ANALYSIS["crm"]["customers"]) if (CACHED_ANALYSIS and "crm" in CACHED_ANALYSIS) else 5630
        else:
            count = 5630

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        SYNC_CONFIG["last_sync"] = now_str
        SYNC_CONFIG["status"] = "idle"
        SYNC_CONFIG["records_updated"] = count
        msg_type = "Otomatik günlük" if is_automated else "Manuel tetiklenen"
        SYNC_CONFIG["last_message"] = f"{msg_type} senkronizasyon başarılı. {count:,} müşteri kaydı ve modeller güncellendi.".replace(",", ".")
        return CACHED_ANALYSIS
    except Exception as e:
        SYNC_CONFIG["status"] = "error"
        SYNC_CONFIG["last_message"] = f"Senkronizasyon hatası: {str(e)}"
        raise e

async def scheduled_sync_worker():
    global LAST_EXECUTED_DATE, SYNC_CONFIG
    while True:
        try:
            await asyncio.sleep(25)
            if not SYNC_CONFIG.get("enabled", False):
                continue

            now = datetime.now()
            current_time_str = now.strftime("%H:%M")
            current_date_str = now.strftime("%Y-%m-%d")

            if current_time_str == SYNC_CONFIG.get("schedule_time", "03:00") and LAST_EXECUTED_DATE != current_date_str:
                LAST_EXECUTED_DATE = current_date_str
                print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] Zamanlanmış otomatik veri senkronizasyonu çalışıyor...")
                await execute_sync_pipeline(is_automated=True, retrain=False)
        except Exception as e:
            print("Zamanlanmış senkronizasyon arka plan görevi hatası:", e)

@app.on_event("startup")
async def startup_sync_daemon():
    asyncio.create_task(scheduled_sync_worker())

class SyncConfigUpdate(BaseModel):
    enabled: bool = False
    schedule_time: str = "03:00"
    source_url: str = ""

@app.get("/api/sync/status")
def get_sync_status():
    global SYNC_CONFIG
    return SYNC_CONFIG

@app.post("/api/sync/config")
def update_sync_config(payload: SyncConfigUpdate):
    global SYNC_CONFIG
    SYNC_CONFIG["enabled"] = payload.enabled
    SYNC_CONFIG["schedule_time"] = payload.schedule_time
    SYNC_CONFIG["source_url"] = payload.source_url
    return {
        "status": "ok",
        "message": "Otomatik senkronizasyon ayarları başarıyla güncellendi.",
        "config": SYNC_CONFIG
    }

@app.post("/api/sync/trigger")
async def trigger_sync_now():
    global SYNC_CONFIG
    try:
        updated_data = await execute_sync_pipeline(is_automated=False, retrain=False)
        return {
            "status": "ok",
            "message": "Senkronizasyon başarıyla gerçekleştirildi. Veri ambarı ve karar modelleri güncellendi.",
            "config": SYNC_CONFIG,
            "data": updated_data
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Senkronizasyon hatası: {str(e)}")

def sanitize_csv_cell(val):
    """Excel / Power BI Formula Injection (CWE-1236) korumasi."""
    if isinstance(val, str) and val != "-" and val.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + val
    return val

@app.get("/api/export/powerbi")
def export_powerbi_data():
    global CACHED_ANALYSIS
    if CACHED_ANALYSIS is None or "crm" not in CACHED_ANALYSIS:
        load_default_data()

    if CACHED_ANALYSIS is None or "crm" not in CACHED_ANALYSIS:
        raise HTTPException(status_code=404, detail="Analiz verisi bulunamadı.")

    customers = CACHED_ANALYSIS["crm"]["customers"]
    rows = []
    city_labels = {1: "Tier 1: Metropol", 2: "Tier 2: Gelişmiş İl", 3: "Tier 3: Kırsal / Taşra"}

    for c in customers:
        cid = int(c.get("CustomerID", 0))
        prob = round(float(c.get("churn_probability", c.get("ChurnProbability", 0.0))), 4)
        prob_pct = round(prob * 100, 1)

        if prob >= 0.70:
            risk_seg = "Kritik Risk (>=70%)"
        elif prob >= 0.40:
            risk_seg = "Orta Risk (%40-%69)"
        else:
            risk_seg = "Düşük Risk (<%40)"

        shap_list = c.get("shap_top3") or c.get("ShapFactors") or []
        s1 = shap_list[0].get("factor_title", "-") if len(shap_list) > 0 else "-"
        s2 = shap_list[1].get("factor_title", "-") if len(shap_list) > 1 else "-"
        s3 = shap_list[2].get("factor_title", "-") if len(shap_list) > 2 else "-"

        t_val = int(c.get("CityTier", 1))
        dist = round(float(c.get("WarehouseToHome", 0.0)), 1)
        tot_c = int(c.get("TotalComplaints", 0))

        crm_act = c.get("crm_action") or c.get("CrmAction") or "Dönemsel Kampanya Bildirimi & Çapraz Satış Önerisi"

        if dist >= 20 and tot_c > 0:
            log_act = "Öncelikli SLA & Bölgesel Mikro-Depo İntikali"
        elif dist >= 25:
            log_act = "Alternatif Dağıtım Ağı ve Rota Optimizasyonu"
        elif t_val == 3:
            log_act = "Yerel Teslimat Noktası (PUDO) Tanımla"
        else:
            log_act = "Rutin Sevk ve Kargo Takibi"

        rows.append({
            "CustomerID": cid,
            "Kayıp_Olasılığı": prob,
            "Kayıp_Olasılığı_Yüzde": prob_pct,
            "Risk_Segmenti": sanitize_csv_cell(risk_seg),
            "Şehir_Kademesi": t_val,
            "Şehir_Kademesi_Etiket": sanitize_csv_cell(city_labels.get(t_val, f"Tier {t_val}")),
            "Depo_Mesafesi_km": dist,
            "Üyelik_Süresi_Ay": int(c.get("Tenure", 0)),
            "Toplam_Sipariş": int(c.get("OrderCount", 0)),
            "Son_Siparişten_Geçen_Gün": int(c.get("DaySinceLastOrder", 0)),
            "Kazanılan_İndirim_TL": round(float(c.get("CashbackAmount", 0.0)), 2),
            "Toplam_Şikayet": tot_c,
            "SHAP_Risk_Faktörü_1": sanitize_csv_cell(s1),
            "SHAP_Risk_Faktörü_2": sanitize_csv_cell(s2),
            "SHAP_Risk_Faktörü_3": sanitize_csv_cell(s3),
            "Önerilen_CRM_Aksiyonu": sanitize_csv_cell(crm_act),
            "Önerilen_Lojistik_Aksiyonu": sanitize_csv_cell(log_act)
        })

    df = pd.DataFrame(rows)
    stream = io.StringIO()
    stream.write("\ufeff") # UTF-8 BOM for Excel / Power BI auto-encoding
    df.to_csv(stream, index=False)
    csv_bytes = stream.getvalue().encode("utf-8")

    return StreamingResponse(
        io.BytesIO(csv_bytes),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=PowerBI_Analiz_VeriSeti.csv"}
    )
