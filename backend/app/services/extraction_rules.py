"""Shared extraction classification rules for report parsing."""

ALLOWED_METRIC_NAMES = {
    "systolic_blood_pressure",
    "diastolic_blood_pressure",
    "fasting_glucose",
    "postmeal_glucose",
    "random_glucose",
    "postmeal_1h_glucose",
    "bedtime_glucose",
    "heart_rate",
    "weight",
    "bmi",
    "total_cholesterol", "triglycerides", "ldl_cholesterol", "hdl_cholesterol",
}

METRIC_NAME_HINT = ", ".join(sorted(ALLOWED_METRIC_NAMES))

ECG_METRIC_LABELS = {
    "pr_interval": "P-R间期",
    "qrs_duration": "QRS时限",
    "qt_qtc": "QT/QTc",
    "sv1": "SV1",
    "rv5": "RV5",
    "rv5_plus_sv1": "RV5+SV1",
    "cardiac_axis": "心电轴",
}

METRIC_NAME_ALIASES = {
    "postprandial_glucose": "postmeal_glucose",
    "postprandial_glucose_2h": "postmeal_glucose",
    "postprandial_2h_glucose": "postmeal_glucose",
}


def filter_metrics(metrics: list[dict]) -> list[dict]:
    """Keep only fixed-tab metric names; everything else must go to lab/exam."""
    normalized = []
    for m in metrics:
        item = dict(m)
        item["metric_name"] = METRIC_NAME_ALIASES.get(item.get("metric_name"), item.get("metric_name"))
        if item["metric_name"] in ALLOWED_METRIC_NAMES:
            normalized.append(item)
    return normalized


def normalize_extraction(data: dict) -> dict:
    """Move known check-up metrics to exam findings; normalize aliases and retain unknowns as lab items."""
    for key in ("metrics", "diagnoses", "medications", "lab_tests", "exam_findings"):
        data[key] = [entry for entry in data.get(key) or [] if isinstance(entry, dict)]
    for entry in data["medications"]:
        for key in ("dosage", "frequency", "drug_name"):
            if not entry.get(key):
                entry[key] = "未识别"
    for field, names in {"lab_tests": ("report_name", "test_name"),
                         "diagnoses": ("disease_name",),
                         "exam_findings": ("finding_category", "finding_desc")}.items():
        for entry in data[field]:
            for key in names:
                if not entry.get(key):
                    entry[key] = "未识别"
    for entry in data["metrics"] + data["lab_tests"] + data["exam_findings"]:
        for key in ("reference_lower", "reference_upper"):
            raw = entry.get(key)
            if isinstance(raw, str) and raw.strip().startswith(("<", ">", "≤", "≥")):
                raw = raw.strip()
                entry[key] = None
                bound = "reference_upper" if raw[0] in "<≤" else "reference_lower"
                entry[bound] = raw.lstrip("<>=≤≥ ")
                entry["reference_text"] = raw
    metrics = data["metrics"]
    kept: list[dict] = []
    exam_items: list[dict] = []
    for m in metrics:
        raw_name = m.get("metric_name")
        name = METRIC_NAME_ALIASES.get(raw_name, raw_name)
        if name in ALLOWED_METRIC_NAMES:
            item = dict(m)
            item["metric_name"] = name
            item["label"] = item.get("label") or name
            kept.append(item)
        elif name in ECG_METRIC_LABELS:
            exam_items.append({
                "finding_category": "心电图",
                "finding_desc": ECG_METRIC_LABELS[name],
                "value_num": m.get("value"),
                "unit": m.get("unit"),
                "conclusion": None,
                **{key: m[key] for key in ("is_abnormal", "is_critical", "measured_at") if key in m},
            })
        else:
            data["lab_tests"].append({**m, "test_name": m.get("label") or name or "未识别",
                                      "report_name": data.get("report_type") or "其他指标"})
    data["metrics"] = kept
    if exam_items:
        data["exam_findings"] = list(data.get("exam_findings") or []) + exam_items
    return data
