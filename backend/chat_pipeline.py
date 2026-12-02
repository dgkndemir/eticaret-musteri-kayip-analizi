import json
import os
import re
from collections import Counter
from llm_pipeline import call_gemini_api


def normalize_tr(text: str) -> str:
    """Turkish-safe case folding (handles İ -> i and I -> ı cleanly)."""
    return (
        str(text or "")
        .replace("İ", "i")
        .replace("I", "ı")
        .lower()
        .strip()
    )


def _detect_department(q: str, departments: list) -> str | None:
    aliases = {
        "Üst Giyim": ["üst giyim", "ust giyim", "tops", "tişört", "tisort", "bluz", "gömlek", "gomlek"],
        "Elbise": ["elbise", "dresses", "dress"],
        "Alt Giyim": ["alt giyim", "bottoms", "pantolon", "etek", "şort", "sort"],
        "İç Giyim & Ev Giyim": ["iç giyim", "ic giyim", "ev giyim", "intimate", "pijama"],
        "Ceket & Dış Giyim": ["ceket", "dış giyim", "dis giyim", "jackets", "mont", "kaban"],
        "Trend Koleksiyon": ["trend"],
        "Genel Giyim": ["genel giyim"],
    }
    for dept in departments:
        if normalize_tr(dept) in q:
            return dept
        for kw in aliases.get(dept, []):
            if kw in q:
                return dept
    return None


def _extract_risk_threshold(q: str) -> tuple[int | None, str | None]:
    """Returns (min_risk_pct, band) from natural Turkish queries."""
    m = re.search(r"(?:%|yüzde\s*|yuzde\s*)(\d{1,3})", q)
    if not m:
        m = re.search(r"(\d{1,3})\s*%", q)
    if m:
        val = max(0, min(100, int(m.group(1))))
        if any(w in q for w in ["altında", "altinda", "düşük", "dusuk", "küçük", "kucuk", "<"]):
            return val, "below"
        return val, "above"

    if any(w in q for w in ["kritik risk", "kritik müşteri", "kritik musteri", "yüksek risk", "yuksek risk", "acil müdahale", "en riskli"]):
        return 70, "above"
    if any(w in q for w in ["orta risk"]):
        return 40, "mid"
    if any(w in q for w in ["düşük risk", "dusuk risk", "sadık müşteri", "sadik musteri"]):
        return 40, "below"
    return None, None


def _extract_city_tier(q: str) -> int | None:
    if re.search(r"\btier\s*3\b", q) or any(w in q for w in ["taşra", "tasra", "kırsal", "kirsal"]):
        return 3
    if re.search(r"\btier\s*2\b", q) or any(w in q for w in ["gelişmiş il", "gelismis il"]):
        return 2
    if re.search(r"\btier\s*1\b", q) or any(w in q for w in ["büyükşehir", "buyuksehir", "metropol"]):
        return 1
    return None


def _extract_distance_km(q: str) -> tuple[int | None, str | None]:
    m = re.search(r"(\d{1,3})\s*km", q)
    if m:
        km = int(m.group(1))
        if km >= 30:
            return km, "critical"
        if km >= 20:
            return km, "far"
        if km >= 10:
            return km, "normal"
        return km, "close"
    if any(w in q for w in ["uzak depo", "kritik mesafe", "uzak bölge", "uzak bolge"]):
        return 20, "far"
    return None, None


def _dedupe_actions(actions: list, limit: int = 4) -> list:
    seen = set()
    out = []
    for act in actions:
        key = (act.get("type"), json.dumps(act.get("params", {}), sort_keys=True, ensure_ascii=False))
        if key not in seen:
            seen.add(key)
            out.append(act)
        if len(out) >= limit:
            break
    return out


def extract_query_context(message: str, analysis: dict, complaints_df=None, reviews_df=None) -> dict:
    """
    Deterministically extracts verified facts and safe UI actions from live
    in-memory analysis structures. Zero eval/exec, zero hallucinated numbers.
    """
    q = normalize_tr(message)
    metrics = analysis.get("metrics", {})
    crm_customers = analysis.get("crm", {}).get("customers", [])
    logistics = analysis.get("logistics", {})
    logistics_customers = logistics.get("customers", [])
    category = analysis.get("category", {})
    all_products = category.get("all_products", [])
    by_department = category.get("by_department", {})

    customer_map = {int(c["CustomerID"]): c for c in crm_customers if "CustomerID" in c}
    product_map = {str(p["ProductID"]): p for p in all_products if "ProductID" in p}

    facts = {
        "platform_ozeti": {
            "toplam_musteri": metrics.get("total_customers", len(crm_customers)),
            "genel_terk_orani_pct": metrics.get("churn_rate_pct", 0.0),
            "kritik_riskli_musteri_70_ustu": metrics.get("high_risk_count", 0),
            "model_roc_auc": metrics.get("roc_auc", 0.0),
            "model_f1_score": metrics.get("f1_score", 0.0),
            "toplam_sikayet": metrics.get("total_complaints", 0),
            "kargo_sikayet_adedi": metrics.get("delivery_complaints", 0),
            "toplam_yorum": metrics.get("total_reviews", 0),
            "ortalama_urun_puani": metrics.get("avg_platform_rating", 0.0),
        }
    }
    actions = []
    matched_sections = []

    # 1. Detect specific Customer IDs or Product IDs mentioned in message
    raw_nums = re.findall(r"#?(\d{3,7})\b", message)
    matched_customers = []
    matched_products = []
    not_found_ids = []

    is_customer_hint = any(w in q for w in ["müşteri", "musteri", "customer", "üye", "uye", "kullanıcı", "kullanici"])
    is_product_hint = any(w in q for w in ["ürün", "urun", "product", "kıyafet", "kiyafet", "kodlu"])

    for num_str in dict.fromkeys(raw_nums):
        num_int = int(num_str)
        in_cust = num_int in customer_map
        in_prod = num_str in product_map

        if in_cust and (not in_prod or is_customer_hint):
            c = customer_map[num_int]
            comp_samples = []
            if complaints_df is not None and not complaints_df.empty and "CustomerID" in complaints_df.columns:
                c_rows = complaints_df[complaints_df["CustomerID"] == num_int]
                for _, r in c_rows.head(5).iterrows():
                    comp_samples.append({
                        "kategori": str(r.get("ComplaintCategory", "")),
                        "niyet": str(r.get("ComplaintIntent", "")),
                        "metin": str(r.get("ComplaintText", ""))[:180],
                    })
            matched_customers.append({
                "CustomerID": num_int,
                "kayip_olasiligi_pct": round(float(c.get("churn_probability", 0.0)) * 100, 1),
                "sehir_kademesi": c.get("CityTierLabel", f"Tier {c.get('CityTier', 1)}"),
                "depo_mesafesi_km": c.get("WarehouseToHome", 0.0),
                "uyelik_suresi_ay": c.get("Tenure", 0),
                "toplam_siparis": c.get("OrderCount", 0),
                "son_siparis_gun": c.get("DaySinceLastOrder", 0),
                "toplam_sikayet": c.get("TotalComplaints", 0),
                "yapilan_indirim_tl": c.get("CashbackAmount", 0.0),
                "shap_risk_faktorleri": [s.get("factor_title") for s in c.get("shap_top3", []) if s.get("is_risk")],
                "onerilen_crm_aksiyonu": c.get("crm_action", ""),
                "ornek_sikayetler": comp_samples,
            })
            actions.append({
                "type": "open_customer_llm",
                "label": f"✨ #{num_int} LLM Stratejisi",
                "params": {"customer_id": num_int},
            })
            if c.get("TotalComplaints", 0) > 0:
                actions.append({
                    "type": "open_customer_complaints",
                    "label": f"📋 #{num_int} Şikayetleri ({c.get('TotalComplaints', 0)})",
                    "params": {"customer_id": num_int},
                })
        elif in_prod:
            p = product_map[num_str]
            low_samples = []
            high_samples = []
            if reviews_df is not None and not reviews_df.empty and "ProductID" in reviews_df.columns:
                p_rows = reviews_df[reviews_df["ProductID"].astype(str) == num_str]
                low_samples = [str(t)[:160] for t in p_rows[p_rows["Rating"] <= 3]["ReviewText"].head(3).tolist()]
                high_samples = [str(t)[:160] for t in p_rows[p_rows["Rating"] >= 4]["ReviewText"].head(2).tolist()]
            matched_products.append({
                "ProductID": num_str,
                "kategori": p.get("DepartmentName", ""),
                "ortalama_puan": p.get("avg_rating", 0.0),
                "yorum_sayisi": p.get("review_count", 0),
                "kok_kusur": p.get("top_defect", ""),
                "kusur_yorum_sayisi": p.get("defect_count", 0),
                "guclu_yon": p.get("top_strength", ""),
                "guclu_yorum_sayisi": p.get("strength_count", 0),
                "tedarikci_aksiyonu": p.get("category_action", ""),
                "ornek_dusuk_yorumlar": low_samples,
                "ornek_yuksek_yorumlar": high_samples,
            })
            actions.append({
                "type": "open_product_reviews",
                "label": f"🔍 Ürün #{num_str} Yorumları",
                "params": {"product_id": num_str},
            })
            actions.append({
                "type": "filter_category",
                "label": f"👗 #{num_str} Tabloda Göster",
                "params": {"dept": "all", "search": num_str},
            })
        elif num_int >= 1000 or is_customer_hint or is_product_hint:
            # Ignore small percentages/years/km already parsed as filter thresholds
            if not re.search(rf"(?:%|yüzde\s*|km\b){num_str}|{num_str}\s*(?:%|km|ay|gün|gun|adet|sipariş|siparis)", q):
                not_found_ids.append(num_str)

    if matched_customers:
        facts["secilen_musteriler"] = matched_customers[:3]
        matched_sections.append("customer")
    if matched_products:
        facts["secilen_urunler"] = matched_products[:3]
        matched_sections.append("product")
    if not_found_ids and not matched_customers and not matched_products:
        facts["bulunamayan_kodlar"] = not_found_ids[:3]

    # 2. Detect CRM Segment / Filter Intent
    city_tier = _extract_city_tier(q)
    risk_val, risk_band = _extract_risk_threshold(q)
    tenure_filter = "all"
    if any(w in q for w in ["yeni müşteri", "yeni musteri", "ilk ay", "1 aydan", "onboarding"]):
        tenure_filter = "new"
    elif any(w in q for w in ["12 ay", "12+ ay", "1 yıl", "1 yil", "eski müşteri", "eski musteri"]):
        tenure_filter = "12plus"

    orders_filter = "all"
    if any(w in q for w in ["tek sipariş", "tek siparis", "1 sipariş", "1 siparis"]):
        orders_filter = "1"
    elif any(w in q for w in ["5+ sipariş", "5 sipariş", "çok sipariş", "cok siparis"]):
        orders_filter = "5plus"

    has_crm_intent = (
        city_tier is not None
        or risk_val is not None
        or tenure_filter != "all"
        or orders_filter != "all"
        or any(w in q for w in ["müşteri", "musteri", "churn", "terk", "risk", "shap", "crm", "en riskli", "ayrıl", "ayril", "aksiyon", "strateji"])
    )

    if has_crm_intent and crm_customers:
        filtered = crm_customers
        if city_tier is not None:
            filtered = [c for c in filtered if int(c.get("CityTier", 0)) == city_tier]
        if risk_val is not None:
            thr = risk_val / 100.0
            if risk_band == "above":
                filtered = [c for c in filtered if float(c.get("churn_probability", 0.0)) >= thr]
            elif risk_band == "mid":
                filtered = [c for c in filtered if 0.40 <= float(c.get("churn_probability", 0.0)) < 0.70]
            elif risk_band == "below":
                filtered = [c for c in filtered if float(c.get("churn_probability", 0.0)) < thr]
        if tenure_filter == "new":
            filtered = [c for c in filtered if int(c.get("Tenure", 0)) <= 1]
        elif tenure_filter == "12plus":
            filtered = [c for c in filtered if int(c.get("Tenure", 0)) > 12]
        if orders_filter == "1":
            filtered = [c for c in filtered if int(c.get("OrderCount", 0)) == 1]
        elif orders_filter == "5plus":
            filtered = [c for c in filtered if int(c.get("OrderCount", 0)) > 5]

        # Also check complaint-only phrasing in CRM context
        complaint_only = any(w in q for w in ["şikayeti olan", "sikayeti olan", "şikayetli", "sikayetli", "en çok şikayet", "en cok sikayet"])
        if complaint_only:
            filtered = [c for c in filtered if int(c.get("TotalComplaints", 0)) > 0]

        sort_key = (lambda x: x.get("TotalComplaints", 0)) if any(w in q for w in ["en çok şikayet", "en cok sikayet"]) else (lambda x: x.get("churn_probability", 0.0))
        top_list = sorted(filtered, key=sort_key, reverse=True)[:5]

        shap_counter = Counter()
        action_counter = Counter()
        for c in filtered:
            for sf in c.get("shap_top3", []):
                if sf.get("is_risk"):
                    shap_counter[sf.get("factor_title", "").split(":")[0].strip()] += 1
            if c.get("crm_action"):
                action_counter[c["crm_action"]] += 1

        avg_prob = round(sum(float(c.get("churn_probability", 0.0)) for c in filtered) / len(filtered) * 100, 1) if filtered else 0.0
        facts["crm_segment_sorgusu"] = {
            "uygulanan_filtreler": {
                "sehir_kademesi": f"Tier {city_tier}" if city_tier else "Tümü",
                "risk_kosulu": f"{'≥' if risk_band == 'above' else ('<' if risk_band == 'below' else '40-70')} %{risk_val}" if risk_val is not None else "Tümü",
                "uyelik": tenure_filter,
                "siparis": orders_filter,
                "sadece_sikayetli": complaint_only,
            },
            "eslesen_musteri_sayisi": len(filtered),
            "ortalama_kayip_olasiligi_pct": avg_prob,
            "en_sik_shap_etkenleri": dict(shap_counter.most_common(4)),
            "en_sik_crm_aksiyonlari": dict(action_counter.most_common(3)),
            "ornek_ilk_5_musteri": [
                {
                    "CustomerID": c["CustomerID"],
                    "risk_pct": round(float(c["churn_probability"]) * 100, 1),
                    "tier": c.get("CityTier"),
                    "sikayet": c.get("TotalComplaints", 0),
                    "depo_km": c.get("WarehouseToHome", 0.0),
                    "aksiyon": c.get("crm_action", ""),
                }
                for c in top_list
            ],
        }
        matched_sections.append("crm")

        # Offer interactive CRM table filter button when query targets a CRM filter
        if any([city_tier is not None, risk_val is not None, tenure_filter != "all", orders_filter != "all", "en riskli" in q]):
            slider_val = risk_val if (risk_val is not None and risk_band == "above") else (70 if "en riskli" in q else 0)
            lbl_parts = []
            if city_tier:
                lbl_parts.append(f"Tier {city_tier}")
            if slider_val > 0:
                lbl_parts.append(f"≥%{slider_val}")
            if tenure_filter == "new":
                lbl_parts.append("Yeni Üye")
            elif tenure_filter == "12plus":
                lbl_parts.append("12+ Ay")
            if orders_filter == "1":
                lbl_parts.append("1 Sipariş")
            elif orders_filter == "5plus":
                lbl_parts.append("5+ Sipariş")
            filter_desc = " & ".join(lbl_parts) if lbl_parts else "CRM Tablosu"
            actions.append({
                "type": "filter_crm",
                "label": f"🔍 CRM'de Filtrele ({filter_desc})",
                "params": {
                    "city": str(city_tier) if city_tier else "all",
                    "min_risk": slider_val,
                    "tenure": tenure_filter,
                    "orders": orders_filter,
                },
            })
            if top_list and not matched_customers:
                top_cid = int(top_list[0]["CustomerID"])
                actions.append({
                    "type": "open_customer_llm",
                    "label": f"✨ En Riskli #{top_cid} LLM Stratejisi",
                    "params": {"customer_id": top_cid},
                })

    # 3. Detect Logistics & Complaints Intent
    dist_km, dist_bucket = _extract_distance_km(q)
    has_logistics_intent = (
        dist_km is not None
        or any(w in q for w in [
            "lojistik", "kargo", "teslimat", "depo", "mesafe", "sevk", "bölge", "bolge",
            "şehir", "sehir", "tier", "şikayet", "sikayet", "iade", "ödeme", "odeme", "pudo"
        ])
    )

    if has_logistics_intent and logistics:
        log_kpis = logistics.get("kpis", {})
        log_filtered = logistics_customers
        if dist_km is not None:
            log_filtered = [c for c in log_filtered if float(c.get("WarehouseToHome", 0.0)) > dist_km]
        if city_tier is not None:
            log_filtered = [c for c in log_filtered if int(c.get("CityTier", 0)) == city_tier]
        delivery_only = any(w in q for w in ["kargo şikayet", "kargo sikayet", "teslimat şikayet", "teslimat sikayet"])
        if delivery_only:
            log_filtered = [c for c in log_filtered if int(c.get("DeliveryComplaints", 0)) > 0]

        facts["lojistik_ve_sikayet_ozeti"] = {
            "kpis": log_kpis,
            "bolgesel_ozet": logistics.get("regional_summary", []),
            "teslimat_alt_kirilimlari": logistics.get("delivery_intents", {}),
            "sikayet_kategorileri": dict(list(logistics.get("complaints_by_category", {}).items())[:6]),
            "depo_mesafe_kovalari": logistics.get("warehouse_distance_buckets", []),
            "mesafe_filtre_eslesen_musteri": len(log_filtered) if (dist_km is not None or delivery_only) else None,
        }
        matched_sections.append("logistics")

        if dist_km is not None or any(w in q for w in ["lojistik", "kargo", "teslimat", "depo", "mesafe"]):
            actions.append({
                "type": "filter_logistics",
                "label": "🚚 Lojistik Panelinde Göster",
                "params": {
                    "distance": dist_bucket or "all",
                    "city": str(city_tier) if city_tier else "all",
                    "complaint_only": delivery_only or any(w in q for w in ["kargo şikayet", "kargo sikayet", "teslimat"]),
                },
            })

    # 4. Detect Category & Product Quality Intent
    detected_dept = _detect_department(q, list(by_department.keys()))
    has_category_intent = (
        detected_dept is not None
        or any(w in q for w in [
            "ürün", "urun", "kategori", "kıyafet", "kiyafet", "kalite", "kusur", "yorum",
            "puan", "rating", "kalıp", "kalip", "kumaş", "kumas", "dikiş", "dikis",
            "fermuar", "tedarikçi", "tedarikci", "en kötü", "en kotu", "en iyi", "en kusurlu", "güçlü yön", "guclu yon"
        ])
    )

    if has_category_intent and category:
        dept_products = [p for p in all_products if (not detected_dept or p.get("DepartmentName") == detected_dept)]
        wants_best = any(w in q for w in ["en iyi", "en yüksek puan", "en yuksek puan", "en beğenilen", "en begenilen", "vitrin"])
        wants_most_defects = any(w in q for w in ["en çok kusur", "en cok kusur", "en kusurlu"])

        if wants_best:
            ranked_products = sorted(dept_products, key=lambda x: (-x.get("avg_rating", 0), -x.get("review_count", 0)))[:5]
        elif wants_most_defects:
            ranked_products = sorted(dept_products, key=lambda x: (-x.get("defect_count", 0), x.get("avg_rating", 5)))[:5]
        else:
            ranked_products = sorted(dept_products, key=lambda x: (x.get("avg_rating", 5), -x.get("defect_count", 0)))[:5]

        dept_summary = (
            {detected_dept: by_department[detected_dept]}
            if detected_dept and detected_dept in by_department
            else {
                k: {
                    "ortalama_puan": v.get("avg_rating"),
                    "yorum_sayisi": v.get("review_count"),
                    "kusurlar": v.get("weak_points"),
                }
                for k, v in by_department.items()
            }
        )

        facts["kategori_ve_urun_ozeti"] = {
            "secilen_kategori": detected_dept or "Tüm Kategoriler",
            "genel_kusur_dagilimi": category.get("overall_weak", {}),
            "genel_guclu_yonler": category.get("overall_strong", {}),
            "departman_performansi": dept_summary,
            "one_cikan_5_urun": [
                {
                    "ProductID": p["ProductID"],
                    "kategori": p["DepartmentName"],
                    "ortalama_puan": p["avg_rating"],
                    "yorum_sayisi": p["review_count"],
                    "kok_kusur": p["top_defect"],
                    "kusur_adedi": p["defect_count"],
                    "guclu_yon": p["top_strength"],
                    "aksiyon": p["category_action"],
                }
                for p in ranked_products
            ],
        }
        matched_sections.append("category")

        if not matched_products or detected_dept:
            actions.append({
                "type": "filter_category",
                "label": f"👗 Kategoride Göster ({detected_dept or 'Tümü'})",
                "params": {"dept": detected_dept or "all", "search": ""},
            })
        if ranked_products and not matched_products:
            first_pid = str(ranked_products[0]["ProductID"])
            actions.append({
                "type": "open_product_reviews",
                "label": f"🔍 Ürün #{first_pid} Yorumları",
                "params": {"product_id": first_pid},
            })

    return {
        "facts": facts,
        "actions": _dedupe_actions(actions, limit=4),
        "matched_sections": matched_sections,
    }


def _build_local_reply(message: str, ctx: dict) -> str:
    """Deterministic Turkish executive synthesis using strictly verified numbers."""
    q = normalize_tr(message)
    facts = ctx["facts"]
    sections = ctx["matched_sections"]
    p = facts["platform_ozeti"]
    lines = []

    wants_overview = any(
        w in q for w in ["genel", "özet", "ozet", "platform", "roc", "auc", "f1", "model başar", "model basar"]
    )

    if facts.get("bulunamayan_kodlar"):
        missing = ", ".join(f"#{x}" for x in facts["bulunamayan_kodlar"])
        lines.append(f"Aradığınız **{missing}** kodu aktif veri setinde bulunamadı.")

    if wants_overview:
        lines.append(
            f"**Platform Geneli Analitik Özet**\n"
            f"- **Toplam Müşteri:** {p['toplam_musteri']:,} | **Genel Terk Oranı (Churn):** %{p['genel_terk_orani_pct']}\n"
            f"- **Kritik Riskli Müşteri (≥%70):** {p['kritik_riskli_musteri_70_ustu']:,} müşteri\n"
            f"- **Model Başarımı (XGBoost):** ROC-AUC %{round(p['model_roc_auc'] * 100, 1)} | F1-Score %{round(p['model_f1_score'] * 100, 1)}\n"
            f"- **Şikayet & Yorum Hacmi:** {p['toplam_sikayet']:,} şikayet ({p['kargo_sikayet_adedi']:,} kargo/teslimat), {p['toplam_yorum']:,} ürün yorumu (Ort. {p['ortalama_urun_puani']}/5.0)"
        )

    if "customer" in sections:
        for c in facts.get("secilen_musteriler", []):
            shaps = ", ".join(c["shap_risk_faktorleri"]) if c["shap_risk_faktorleri"] else "Belirgin pozitif SHAP riski yok"
            lines.append(
                f"**Müşteri #{c['CustomerID']} Analizi**\n"
                f"- **Kayıp Olasılığı:** %{c['kayip_olasiligi_pct']} | **Bölge:** {c['sehir_kademesi']} ({c['depo_mesafesi_km']} km)\n"
                f"- **Profil:** {c['uyelik_suresi_ay']} ay üyelik, {c['toplam_siparis']} sipariş, son sipariş {c['son_siparis_gun']} gün önce, {c['toplam_sikayet']} şikayet\n"
                f"- **Riski Tetikleyen SHAP Faktörleri:** {shaps}\n"
                f"- **Önerilen CRM Aksiyonu:** {c['onerilen_crm_aksiyonu']}"
            )
            if c["ornek_sikayetler"]:
                top_cats = ", ".join(sorted({s["kategori"] for s in c["ornek_sikayetler"] if s["kategori"]}))
                lines.append(f"- **Son Şikayet Kategorileri:** {top_cats}")

    if "product" in sections:
        for pr in facts.get("secilen_urunler", []):
            lines.append(
                f"**Ürün #{pr['ProductID']} ({pr['kategori']}) Kalite Özeti**\n"
                f"- **Ortalama Puan:** {pr['ortalama_puan']} / 5.0 ({pr['yorum_sayisi']} yorum)\n"
                f"- **Başlıca Kök Kusur:** {pr['kok_kusur']} ({pr['kusur_yorum_sayisi']} yorum)\n"
                f"- **Güçlü Yön:** {pr['guclu_yon']} ({pr['guclu_yorum_sayisi']} yorum)\n"
                f"- **Önerilen Tedarikçi Aksiyonu:** {pr['tedarikci_aksiyonu']}"
            )

    if "crm" in sections and not ("customer" in sections and len(sections) == 1):
        seg = facts["crm_segment_sorgusu"]
        f_info = seg["uygulanan_filtreler"]
        lines.append(
            f"**CRM Risk Segmenti Özeti ({f_info['sehir_kademesi']} | Risk: {f_info['risk_kosulu']})**\n"
            f"- **Eşleşen Müşteri Sayısı:** {seg['eslesen_musteri_sayisi']:,} müşteri (Ortalama kayıp olasılığı: %{seg['ortalama_kayip_olasiligi_pct']})"
        )
        if seg["en_sik_shap_etkenleri"]:
            top_shaps = ", ".join(f"{k} ({v})" for k, v in list(seg["en_sik_shap_etkenleri"].items())[:3])
            lines.append(f"- **En Yaygın Risk Faktörleri (SHAP):** {top_shaps}")
        if seg["ornek_ilk_5_musteri"]:
            sample_str = ", ".join(f"#{m['CustomerID']} (%{m['risk_pct']})" for m in seg["ornek_ilk_5_musteri"])
            lines.append(f"- **Öne Çıkan İlk 5 Müşteri:** {sample_str}")

    if "logistics" in sections:
        log = facts["lojistik_ve_sikayet_ozeti"]
        k = log["kpis"]
        lines.append(
            f"**Lojistik ve Şikayet Performansı**\n"
            f"- **Kargo/Teslimat Şikayeti:** {k.get('delivery_complaints', 0):,} adet (Tüm şikayetlerin %{k.get('delivery_complaint_share_pct', 0)}'i)\n"
            f"- **Kargo Şikayetinin Etkisi:** Kargo şikayeti olanlarda terk oranı %{k.get('churn_rate_with_delivery', 0)}, olmayanlarda %{k.get('churn_rate_without_delivery', 0)} (+%{k.get('delivery_churn_lift_pct', 0)} artış)\n"
            f"- **Kritik Mesafe (>20 km):** {k.get('critical_distance_customers', 0):,} müşteri (Ortalama mesafe: {k.get('avg_distance', 0)} km, terk oranı: %{k.get('critical_distance_churn_pct', 0)})\n"
            f"- **Tier 3 (Kırsal) Kayıp Oranı:** %{k.get('tier3_churn', 0)}"
        )
        if log.get("mesafe_filtre_eslesen_musteri") is not None:
            lines.append(f"- **Sorgulanan Mesafe/Kargo Filtresine Uyan Müşteri:** {log['mesafe_filtre_eslesen_musteri']:,}")

    if "category" in sections and not ("product" in sections and len(sections) == 1):
        cat = facts["kategori_ve_urun_ozeti"]
        weak_top = ", ".join(f"{k}: {v:,}" for k, v in sorted(cat["genel_kusur_dagilimi"].items(), key=lambda x: -x[1])[:3])
        lines.append(
            f"**Kategori ve Ürün Kalitesi ({cat['secilen_kategori']})**\n"
            f"- **En Sık Bildirilen Kusurlar:** {weak_top}"
        )
        if cat["one_cikan_5_urun"]:
            prod_bullets = "\n".join(
                f"  - **#{pr['ProductID']}** ({pr['kategori']}) — Puan: {pr['ortalama_puan']}/5, Kusur: {pr['kok_kusur']} ({pr['kusur_adedi']} yorum)"
                for pr in cat["one_cikan_5_urun"]
            )
            lines.append(f"- **Öne Çıkan 5 Ürün:**\n{prod_bullets}")

    if not lines:
        lines.append(
            f"**Platform Geneli Analitik Özet**\n"
            f"- **Toplam Müşteri:** {p['toplam_musteri']:,} | **Genel Terk Oranı (Churn):** %{p['genel_terk_orani_pct']}\n"
            f"- **Kritik Riskli Müşteri (≥%70):** {p['kritik_riskli_musteri_70_ustu']:,} müşteri\n"
            f"- **Model Başarımı (XGBoost):** ROC-AUC %{round(p['model_roc_auc'] * 100, 1)} | F1-Score %{round(p['model_f1_score'] * 100, 1)}\n"
            f"- **Şikayet & Yorum Hacmi:** {p['toplam_sikayet']:,} şikayet ({p['kargo_sikayet_adedi']:,} kargo/teslimat), {p['toplam_yorum']:,} ürün yorumu (Ort. {p['ortalama_urun_puani']}/5.0)\n\n"
            f"Belirli bir müşteri (`#50001`), ürün (`#1080`), şehir kademesi (`Tier 3 %70+`) veya kategori (`Elbise`) hakkında soru sorabilirsiniz."
        )

    return "\n\n".join(lines)


def answer_data_chat(
    message: str,
    analysis: dict,
    complaints_df=None,
    reviews_df=None,
    history: list = None,
    api_key: str = None,
    requested_model: str = None,
) -> dict:
    """
    Answers user questions grounded strictly in live dashboard data.
    Uses Google Gemini when available, with deterministic local fallback.
    """
    ctx = extract_query_context(message, analysis, complaints_df=complaints_df, reviews_df=reviews_df)
    key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")

    if key and requested_model != "local":
        recent_history = (history or [])[-6:]
        history_text = ""
        if recent_history:
            formatted_turns = []
            for item in recent_history:
                role_lbl = "Kullanıcı" if item.get("role") == "user" else "Asistan"
                formatted_turns.append(f"{role_lbl}: {str(item.get('content', ''))[:400]}")
            history_text = "ÖNCEKİ SOHBET GEÇMİŞİ:\n" + "\n".join(formatted_turns) + "\n\n"

        prompt = f"""Sen bir E-Ticaret Müşteri Kaybı (Churn) ve Kalite Karar Destek Sistemi'nin (DSS) Kıdemli Veri Analisti ve AI Asistanısın.

KESİN KURALLAR:
1. Yalnızca aşağıda verilen "DOĞRULANMIŞ SİSTEM VERİLERİ" JSON'undaki gerçek sayı ve kayıtları kullan. Asla yeni sayı, tarih, müşteri/ürün kodu veya uydurma kupon kodu (örn: INDIRIM20) UYDURMA.
2. Veri bağlamında bulunmayan bir bilgi sorulursa, elindeki en yakın gerçek veriyi paylaş ve ilgili kaydın veri setinde bulunmadığını dürüstçe belirt.
3. Kısa, net, yöneticiye yönelik, maddeli ve eyleme dönük TÜRKÇE yanıt ver (gereksiz uzun giriş cümleleri yazma, en fazla 180-220 kelime).
4. Önemli sayı ve kavramları **kalın** vurgula; ham JSON veya kod bloğu basma.

DOĞRULANMIŞ SİSTEM VERİLERİ:
{json.dumps(ctx["facts"], ensure_ascii=False)}

{history_text}KULLANICININ GÜNCEL SORUSU:
{message}
"""
        try:
            raw_resp, active_model = call_gemini_api(
                prompt,
                api_key=key,
                requested_model=requested_model,
                max_output_tokens=1000,
            )
            if raw_resp and raw_resp.strip():
                return {
                    "reply": raw_resp.strip(),
                    "actions": ctx["actions"],
                    "model_used": f"Google {active_model} (Canlı LLM)",
                }
        except Exception as e:
            print("[CHAT] Gemini API çağrısı başarısız, yerel veri motoruna geçiliyor:", e)

    model_label = "Yerel Analitik Veri Motoru (Güvenli Mod)"
    if requested_model and requested_model not in ("auto", "local") and key:
        model_label = f"Yerel Analitik Veri Motoru ({requested_model} erişilemediği için devreye girdi)"

    return {
        "reply": _build_local_reply(message, ctx),
        "actions": ctx["actions"],
        "model_used": model_label,
    }
