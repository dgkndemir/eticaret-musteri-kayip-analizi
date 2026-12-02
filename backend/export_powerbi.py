import os
import sys
import pandas as pd
from ml_pipeline import process_data, train_model, get_crm_action


def sanitize_csv_cell(val):
    """Excel / Power BI Formula Injection (CWE-1236) korumasi."""
    if isinstance(val, str) and val != "-" and val.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + val
    return val


def resolve_data_dir(base_dir: str) -> str:
    candidates = [
        base_dir,
        os.path.join(os.path.dirname(base_dir), "sample_data"),
        os.path.join(base_dir, "sample_data"),
    ]
    for c_dir in candidates:
        if (
            os.path.isfile(os.path.join(c_dir, "Musteriler.csv"))
            and os.path.isfile(os.path.join(c_dir, "Sikayetler.csv"))
            and os.path.isfile(os.path.join(c_dir, "Yorumlar.csv"))
        ):
            return c_dir
    raise FileNotFoundError(
        "Musteriler.csv, Sikayetler.csv ve Yorumlar.csv dosyalari backend/ veya sample_data/ dizininde bulunamadi."
    )


def export_powerbi_dataset(output_path: str = None):
    base_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = resolve_data_dir(base_dir)
    out_csv = output_path or os.path.join(os.path.dirname(base_dir), "PowerBI_Analiz_VeriSeti.csv")

    print(f"Reading datasets from {data_dir}...")
    cust_df = pd.read_csv(os.path.join(data_dir, "Musteriler.csv"))
    comp_df = pd.read_csv(os.path.join(data_dir, "Sikayetler.csv"))
    rev_df = pd.read_csv(os.path.join(data_dir, "Yorumlar.csv"))

    clean_df = process_data(cust_df, comp_df, rev_df)
    ml_results = train_model(clean_df, retrain=True)

    clean_df["churn_probability"] = ml_results["churn_probabilities"]
    shap_top3 = ml_results["shap_top3"]

    # Delivery complaints count
    log_comp = comp_df[comp_df["ComplaintCategory"].isin(["DELIVERY", "SHIPPING"])]
    del_counts = log_comp.groupby("CustomerID").size().to_dict()
    clean_df["DeliveryComplaints"] = clean_df["CustomerID"].map(del_counts).fillna(0).astype(int)

    # City Tier Labels
    city_labels = {
        1: "Tier 1: Metropol",
        2: "Tier 2: Gelişmiş İl",
        3: "Tier 3: Kırsal / Taşra",
    }

    # Build Power BI Export Rows
    rows = []
    for pos, (_, row) in enumerate(clean_df.iterrows()):
        cid = int(row["CustomerID"])
        prob = round(float(row["churn_probability"]), 4)
        prob_pct = round(prob * 100, 1)

        if prob >= 0.70:
            risk_seg = "Kritik Risk (>=70%)"
        elif prob >= 0.40:
            risk_seg = "Orta Risk (%40-%69)"
        else:
            risk_seg = "Düşük Risk (<%40)"

        shap_list = shap_top3[pos] if pos < len(shap_top3) else []
        s1 = shap_list[0].get("factor_title", "-") if len(shap_list) > 0 else "-"
        s2 = shap_list[1].get("factor_title", "-") if len(shap_list) > 1 else "-"
        s3 = shap_list[2].get("factor_title", "-") if len(shap_list) > 2 else "-"

        dist = round(float(row.get("WarehouseToHome", 0.0)), 1)
        del_c = int(row.get("DeliveryComplaints", 0))
        t_val = int(row.get("CityTier", 1))
        tot_c = int(row.get("TotalComplaints", 0))
        days_order = int(row.get("DaySinceLastOrder", 0))
        ord_c = int(row.get("OrderCount", 1))
        ten = int(row.get("Tenure", 0))
        cashback = round(float(row.get("CashbackAmount", 0.0)), 2)

        # CRM action
        crm_act = get_crm_action(
            prob,
            tot_c,
            days_order,
            ord_c,
            ten,
            cashback,
            city_tier=t_val,
            dist=dist,
        )

        # Logistics action
        if del_c > 0 and dist >= 20:
            log_act = "Öncelikli SLA & Bölgesel Mikro-Depo İntikali"
        elif del_c > 0:
            log_act = "Kargo Firması İncelemesi & Öncelikli Hızlı Teslimat"
        elif dist >= 25:
            log_act = "Alternatif Dağıtım Ağı ve Rota Optimizasyonu"
        elif t_val == 3:
            log_act = "Yerel Teslimat Noktası (PUDO) Tanımla"
        else:
            log_act = "Rutin Sevk ve Kargo Takibi"

        rows.append({
            "CustomerID": cid,
            "Gercek_Kayıp_Durumu": int(row.get("Churn", 0)),
            "Kayıp_Olasılığı": prob,
            "Kayıp_Olasılığı_Yüzde": prob_pct,
            "Risk_Segmenti": sanitize_csv_cell(risk_seg),
            "Şehir_Kademesi": t_val,
            "Şehir_Kademesi_Etiket": sanitize_csv_cell(city_labels.get(t_val, f"Tier {t_val}")),
            "Depo_Mesafesi_km": dist,
            "Üyelik_Süresi_Ay": ten,
            "Toplam_Sipariş": ord_c,
            "Son_Siparişten_Geçen_Gün": days_order,
            "Kazanılan_İndirim_TL": cashback,
            "Toplam_Şikayet": tot_c,
            "Kargo_Teslimat_Şikayeti": del_c,
            "SHAP_Risk_Faktörü_1": sanitize_csv_cell(s1),
            "SHAP_Risk_Faktörü_2": sanitize_csv_cell(s2),
            "SHAP_Risk_Faktörü_3": sanitize_csv_cell(s3),
            "Önerilen_CRM_Aksiyonu": sanitize_csv_cell(crm_act),
            "Önerilen_Lojistik_Aksiyonu": sanitize_csv_cell(log_act),
        })

    export_df = pd.DataFrame(rows)
    export_df.to_csv(out_csv, index=False, encoding="utf-8-sig")
    print(f"Power BI dataset successfully saved to: {out_csv} ({len(export_df)} records)")
    return out_csv


if __name__ == "__main__":
    out_arg = sys.argv[1] if len(sys.argv) > 1 else None
    export_powerbi_dataset(output_path=out_arg)
