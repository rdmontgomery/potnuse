"""Real New Orleans 311 + EG2 (270M text) + Jev experiment suite for the Haze talk.

Run:
    uv run python -m lab.nola311 [--no-jev] [--no-eg2]

Writes:
    packages/calibration-lab/results/nola311/results.json
    packages/calibration-lab/results/nola311/summary.md

All Jev API responses and EG2 embeddings are cached under packages/calibration-lab/cache/
so re-runs are instant and pay API/CPU cost once.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.linear_model import LogisticRegression, LogisticRegressionCV
from sklearn.model_selection import StratifiedKFold, StratifiedShuffleSplit
from sklearn.naive_bayes import MultinomialNB
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from . import embed, jev, metrics, recal

ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = ROOT.parent.parent
DEFAULT_CSV = REPO_ROOT / "311_OPCD_Calls_(2012-Present)_20261122.csv"
OUT_DIR = ROOT / "results" / "nola311"

INFRA_TYPES = {
    "Drainage",
    "Roads and Streets",
    "Streetlights",
    "Traffic Signals",
    "Tree Service",
    "Street and Traffic Signs",
}
BAD_STATUS = {
    "Duplicate Request",
    "Duplicate Case",
    "Invalid Request",
    "Invalid Case",
    "Not Enough Information - Resubmittal Required",
    "Not Enough Information- Resubmittal Required",
}

NOLA_JEV_QUESTION = {
    "six_month_backlog": {
        "type": "noul",
        "instructions": (
            "Will this New Orleans 311 infrastructure ticket take more than 180 days to close "
            "(sit in the 6-month backlog) rather than being resolved within 180 days?"
        ),
        "criteria": {
            "true": "Chronic backlog item: clogged catch basin, streetlight request/outage, traffic sign, curb/sidewalk, ditch maintenance, tree trim, or low-urgency maintenance.",
            "false": "Urgent or fast-turnaround issue: water main break, abandoned service cut, debris in driving lanes, street flooding, or urgent road hazard likely resolved inside 6 months.",
        },
    }
}

FANOUT_QUESTIONS = {
    "real_disaster": {
        "type": "noul",
        "instructions": "Is this post reporting a real emergency, disaster, or dangerous incident happening now or just happened?",
        "criteria": {
            "true": "Real-world emergency, flood, fire, crash, storm damage, or hazard.",
            "false": "Figurative language, metaphor, joke, media title, or casual chatter.",
        },
    },
    "literal_use": {
        "type": "noul",
        "instructions": "Are the hazard words in this post used literally rather than figuratively, sarcastically, or as slang?",
        "criteria": {
            "true": "Literal description of physical reality.",
            "false": "Metaphor, hyperbole, meme, song/movie title, or joke.",
        },
    },
    "happening_now": {
        "type": "noul",
        "instructions": "Does this post describe an event currently underway or that just happened recently?",
        "criteria": {
            "true": "Active or very recent event.",
            "false": "Historical reference, hypothetical, future drill, or timeless statement.",
        },
    },
    "physical_hazard": {
        "type": "noul",
        "instructions": "Does this post describe an actual physical hazard to people, infrastructure, or property?",
        "criteria": {
            "true": "Concrete physical danger, damage, flood, fire, collision, or disruption.",
            "false": "No physical danger involved.",
        },
    },
    "news_or_eyewitness": {
        "type": "noul",
        "instructions": "Does this post read like an eyewitness report, emergency alert, or local news dispatch?",
        "criteria": {
            "true": "Reporting tone, location details, crews responding, or alert framing.",
            "false": "Personal banter, commentary, or entertainment.",
        },
    },
    "severe_impact": {
        "type": "noul",
        "instructions": "Would this situation warrant immediate emergency crew response or urgent triage?",
        "criteria": {
            "true": "High-severity incident needing prompt response.",
            "false": "Low-severity or non-incident.",
        },
    },
}


def load_nola311(csv_path: Path = DEFAULT_CSV) -> pd.DataFrame:
    df = pd.read_csv(csv_path, low_memory=False)
    df["created"] = pd.to_datetime(df["Date Created"], format="%m/%d/%Y %I:%M:%S %p", errors="coerce")
    df["closed"] = pd.to_datetime(df["Date Closed"], format="%m/%d/%Y %I:%M:%S %p", errors="coerce")
    df["days"] = (df["closed"] - df["created"]).dt.total_seconds() / 86400.0
    df["year"] = df["created"].dt.year

    # Clean post-migration 2021-2025 infrastructure subset (avoids 2019 migration dump & 2026 right-censoring)
    df["Request Type"] = df["Request Type"].astype(str).str.strip()
    df["Request Reason"] = df["Request Reason"].fillna("Unknown").astype(str).str.strip()
    df["Responsible Agency"] = df["Responsible Agency"].fillna("Unknown").astype(str).str.strip()
    df["Council District"] = df["Council District"].fillna("Unknown").astype(str).str.strip()
    df["Address"] = df["Address"].fillna("New Orleans").astype(str).str.strip()

    sub = df[
        (df["year"] >= 2021)
        & (df["year"] <= 2025)
        & (df["Request Type"].isin(INFRA_TYPES))
        & (~df["Status"].isin(BAD_STATUS))
    ].copy()

    sub["backlog_180d"] = (
        ((sub["Request Status"] == "Closed") & (sub["days"] > 180)) | (sub["Request Status"] == "Pending")
    ).astype(int)
    sub["fast_14d"] = ((sub["Request Status"] == "Closed") & (sub["days"] >= 0) & (sub["days"] <= 14)).astype(int)

    sub["month"] = sub["created"].dt.month
    sub["dow"] = sub["created"].dt.day_of_week
    sub["hour"] = sub["created"].dt.hour
    sub["lat"] = pd.to_numeric(sub["Latitude"], errors="coerce").replace(0, np.nan).fillna(29.96)
    sub["lon"] = pd.to_numeric(sub["Longitude"], errors="coerce").replace(0, np.nan).fillna(-90.07)
    sub["date"] = sub["created"].dt.date

    # Daily volume in storm-sensitive types (Drainage + Roads + Trees)
    wet_mask = sub["Request Type"].isin({"Drainage", "Roads and Streets", "Tree Service"})
    daily_wet = sub[wet_mask].groupby("date").size()
    storm_dates = set(daily_wet[daily_wet >= 80].index)
    sub["daily_wet_vol"] = sub["date"].map(daily_wet).fillna(0).astype(int)
    sub["is_storm_day"] = sub["date"].isin(storm_dates)

    # Clean 1-line intake text card for EG2 & Jev
    dow_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    month_names = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    sub["text"] = [
        f"{rt} — {rr} at {addr} (District {dist}, {ag}), {dow_names[dw]} {month_names[mo]} {hr:02d}:00"
        for rt, rr, addr, dist, ag, dw, mo, hr in zip(
            sub["Request Type"],
            sub["Request Reason"],
            sub["Address"],
            sub["Council District"],
            sub["Responsible Agency"],
            sub["dow"],
            sub["month"],
            sub["hour"],
        )
    ]
    return sub.sort_values("created").reset_index(drop=True)


def _tabular_features(tr: pd.DataFrame, *others: pd.DataFrame):
    cat_cols = ["Request Type", "Request Reason", "Responsible Agency", "Council District"]
    num_cols = ["month", "dow", "hour", "lat", "lon"]
    pre = ColumnTransformer([
        ("cat", OneHotEncoder(handle_unknown="ignore"), cat_cols),
        ("num", StandardScaler(), num_cols),
    ])
    X_tr = pre.fit_transform(tr[cat_cols + num_cols])
    Xs = [pre.transform(d[cat_cols + num_cols]) for d in others]

    ohe_nb = OneHotEncoder(handle_unknown="ignore")
    nb_cols = cat_cols + ["month", "dow", "hour"]
    Xnb_tr = ohe_nb.fit_transform(tr[nb_cols].astype(str))
    Xnbs = [ohe_nb.transform(d[nb_cols].astype(str)) for d in others]
    return X_tr, Xs, Xnb_tr, Xnbs


def bucket_audit(p: np.ndarray, y: np.ndarray, thresh: float = 0.90) -> dict:
    m = p >= thresh
    n = int(m.sum())
    real = float(y[m].mean()) if n else float("nan")
    return dict(threshold=thresh, n=n, share=float(m.mean()), real=real, false=1.0 - real if n else float("nan"))


def run_temporal_and_buckets(df: pd.DataFrame) -> dict:
    import lightgbm as lgb

    tr = df[df["year"] <= 2023]
    # Use first 1000 rows of 2024 as calibration set, rest of 2024-2025 as test
    later = df[df["year"] >= 2024]
    cal = later.iloc[:1000]
    te = later.iloc[1000:]

    X_tr, (X_cal, X_te), Xnb_tr, (Xnb_cal, Xnb_te) = _tabular_features(tr, cal, te)
    y_tr, y_cal, y_te = tr["backlog_180d"].values, cal["backlog_180d"].values, te["backlog_180d"].values

    models = {
        "nb": (MultinomialNB().fit(Xnb_tr, y_tr), Xnb_cal, Xnb_te),
        "lr": (LogisticRegression(max_iter=500).fit(X_tr, y_tr), X_cal, X_te),
        "gbm": (
            lgb.LGBMClassifier(n_estimators=200, learning_rate=0.05, num_leaves=31, n_jobs=1, verbose=-1, random_state=0).fit(
                X_tr, y_tr
            ),
            X_cal,
            X_te,
        ),
    }

    out = {
        "n_train": len(tr),
        "n_cal": len(cal),
        "n_test": len(te),
        "base_rate_train": float(y_tr.mean()),
        "base_rate_test": float(y_te.mean()),
        "models": {},
    }
    raw_cal_scores = {}
    raw_te_scores = {}
    for name, (m, xc, xt) in models.items():
        pc = m.predict_proba(xc)[:, 1]
        pt = m.predict_proba(xt)[:, 1]
        raw_cal_scores[name] = pc
        raw_te_scores[name] = pt
        platt = recal.Platt().fit(pc, y_cal)
        pt_platt = platt.predict(pt)
        temp = recal.Temperature().fit(pc, y_cal)
        out["models"][name] = dict(
            raw=dict(
                auc=metrics.auc(pt, y_te),
                brier=metrics.brier(pt, y_te),
                ece10=metrics.ece(pt, y_te),
                mean_p=float(pt.mean()),
                bucket_90=bucket_audit(pt, y_te, 0.90),
                bucket_95=bucket_audit(pt, y_te, 0.95),
                T_fit=temp.T,
            ),
            platt=dict(
                a=platt.a,
                b=platt.b,
                auc=metrics.auc(pt_platt, y_te),
                brier=metrics.brier(pt_platt, y_te),
                ece10=metrics.ece(pt_platt, y_te),
                mean_p=float(pt_platt.mean()),
                bucket_90=bucket_audit(pt_platt, y_te, 0.90),
            ),
        )

    # Label budget curve (Slide 5): repair drifted LightGBM with n = 50..1600 labels
    rng = np.random.default_rng(42)
    pool_p = raw_te_scores["gbm"]
    pool_y = y_te
    # Hold out 10,000 rows for eval, sample cal budgets from remainder
    eval_idx = np.arange(len(pool_y) - 10000, len(pool_y))
    src_idx = np.arange(0, len(pool_y) - 10000)
    budget_rows = []
    for n in (50, 100, 200, 400, 800, 1600):
        accs = {"temperature": [], "platt": [], "isotonic": []}
        for _ in range(20):
            pick = rng.choice(src_idx, size=n, replace=False)
            for mk, cls in (("temperature", recal.Temperature), ("platt", recal.Platt), ("isotonic", recal.Isotonic)):
                cal_m = cls().fit(pool_p[pick], pool_y[pick])
                accs[mk].append(metrics.ece(cal_m.predict(pool_p[eval_idx]), pool_y[eval_idx]))
        budget_rows.append(dict(n=n, **{k: float(np.mean(v)) for k, v in accs.items()}))
    out["label_budget_curve"] = dict(
        raw_ece=metrics.ece(pool_p[eval_idx], pool_y[eval_idx]),
        rows=budget_rows,
    )

    # Storm vs calm shift on 2024-2025 Drainage+Roads+Trees (Slide 6)
    wet_te = te[te["Request Type"].isin({"Drainage", "Roads and Streets", "Tree Service"})]
    # Re-predict on wet_te using Platt-calibrated (on calm) GBM
    wet_idx = te["Request Type"].isin({"Drainage", "Roads and Streets", "Tree Service"}).values
    p_gbm_platt_all = recal.Platt().fit(raw_cal_scores["gbm"], y_cal).predict(raw_te_scores["gbm"])
    p_wet = p_gbm_platt_all[wet_idx]
    y_wet = y_te[wet_idx]
    st_mask = wet_te["is_storm_day"].values
    mid_calm = (~st_mask) & (p_wet >= 0.45) & (p_wet <= 0.55)
    mid_storm = st_mask & (p_wet >= 0.45) & (p_wet <= 0.55)
    out["storm_shift"] = dict(
        calm_n=int((~st_mask).sum()),
        storm_n=int(st_mask.sum()),
        calm_base_rate=float(y_wet[~st_mask].mean()),
        storm_base_rate=float(y_wet[st_mask].mean()),
        calm_ece=metrics.ece(p_wet[~st_mask], y_wet[~st_mask]),
        storm_ece=metrics.ece(p_wet[st_mask], y_wet[st_mask]),
        p50_calm_n=int(mid_calm.sum()),
        p50_calm_rate=float(y_wet[mid_calm].mean()) if mid_calm.any() else None,
        p50_storm_n=int(mid_storm.sum()),
        p50_storm_rate=float(y_wet[mid_storm].mean()) if mid_storm.any() else None,
    )

    # Flagged-only vs 3% random audit loop on chronological 2024-2025 batches (Slide 7)
    # Use threshold 0.65 (high-confidence flagged); a "miss" is a y=1 below threshold.
    batch_size = 500
    thresh = 0.65
    p_stream = raw_te_scores["gbm"]
    y_stream = y_te
    n_batches = len(y_stream) // batch_size
    rng_a = np.random.default_rng(7)
    true_m, flag_m, audit3_m = [], [], []
    for b in range(n_batches):
        sl = slice(b * batch_size, (b + 1) * batch_size)
        pb, yb = p_stream[sl], y_stream[sl]
        below = pb < thresh
        tm = float(yb[below].sum())
        true_m.append(tm)
        flag_m.append(0.0)  # flagged-only never inspects pb < thresh
        # 3% uniform random audit across batch, Horvitz-Thompson weighted by 1 / 0.03
        k_aud = max(1, int(round(0.03 * batch_size)))
        aud_idx = rng_a.choice(batch_size, size=k_aud, replace=False)
        est = float(((pb[aud_idx] < thresh) & (yb[aud_idx] == 1)).sum() * (batch_size / k_aud))
        audit3_m.append(est)
    out["audit_loop"] = dict(
        batch_size=batch_size,
        n_batches=n_batches,
        threshold=thresh,
        mean_true_misses=float(np.mean(true_m)),
        mean_flagged_est=float(np.mean(flag_m)),
        mean_audit3_est=float(np.mean(audit3_m)),
    )
    return out


def run_cover_and_starvation(df: pd.DataFrame, use_eg2: bool = True, use_jev: bool = True, n_jev: int = 300) -> dict:
    # Balanced chronological sample from 2023-2025: 2000 train pool + 300 held-out 2025 test tickets
    pool_df = df[df["year"].isin([2023, 2024])].sample(n=2000, random_state=42).reset_index(drop=True)
    test_df = df[df["year"] == 2025].sample(n=n_jev, random_state=7).reset_index(drop=True)

    y_pool = pool_df["backlog_180d"].values
    y_test = test_df["backlog_180d"].values

    out: dict = {"n_pool": len(pool_df), "n_test": len(test_df), "test_base_rate": float(y_test.mean())}

    # 1. Embed with EG2 270M text encoder (or fallback LSA)
    enc = "eg2" if use_eg2 else "lsa"
    all_texts = pool_df["text"].tolist() + test_df["text"].tolist()
    Z_all = embed.embed(
        all_texts,
        encoder=enc,
        prompt=embed.PROMPTS["classification"] if use_eg2 else "",
        digest=f"nola311-2300-{enc}",
    )
    Z_pool, Z_test = Z_all[: len(pool_df)], Z_all[len(pool_df) :]
    d = Z_pool.shape[1]
    out["encoder"] = enc
    out["embed_dim"] = int(d)

    # Cover wall sweep on EG2 embeddings (Slide 4)
    cover_rows = []
    for n in (25, 50, 100, 200, 400, 800, 1600):
        ece_w, ece_r, sep_cnt, w_norms = [], [], 0, []
        for rep in range(3):
            sss = StratifiedShuffleSplit(n_splits=1, train_size=n, random_state=100 + rep)
            idx, _ = next(sss.split(Z_pool, y_pool))
            m_wall = LogisticRegression(C=1e5, max_iter=300, tol=1e-3).fit(Z_pool[idx], y_pool[idx])
            m_ridge = LogisticRegressionCV(
                Cs=np.logspace(-2, 2, 7), cv=min(4, int(np.bincount(y_pool[idx]).min())), max_iter=300, tol=1e-3
            ).fit(Z_pool[idx], y_pool[idx])
            tr_acc = float((m_wall.predict(Z_pool[idx]) == y_pool[idx]).mean())
            if tr_acc >= 0.995:
                sep_cnt += 1
            w_norms.append(float(np.linalg.norm(m_wall.coef_)))
            ece_w.append(metrics.ece(m_wall.predict_proba(Z_test)[:, 1], y_test))
            ece_r.append(metrics.ece(m_ridge.predict_proba(Z_test)[:, 1], y_test))
        cover_rows.append(dict(
            n=n,
            d=int(d),
            ratio=round(n / d, 4),
            separable=sep_cnt / 3.0,
            w_norm=float(np.mean(w_norms)),
            ece_wall=float(np.mean(ece_w)),
            ece_ridge=float(np.mean(ece_r)),
        ))
    out["cover"] = cover_rows

    # 6-ticket extreme confidence check (on 2D SVD of Z_pool)
    from sklearn.decomposition import PCA
    pca = PCA(n_components=2, random_state=0).fit(Z_pool)
    Z2_tr, Z2_te = pca.transform(Z_pool), pca.transform(Z_test)
    pos3 = np.where(y_pool == 1)[0][:3]
    neg3 = np.where(y_pool == 0)[0][:3]
    six = np.concatenate([pos3, neg3])
    m6 = LogisticRegression(C=1e6, max_iter=1000).fit(Z2_tr[six], y_pool[six])
    p6 = m6.predict_proba(Z2_te)[:, 1]
    extreme = (p6 >= 0.99) | (p6 <= 0.01)
    wrong_ext = float(((p6 >= 0.5).astype(int) != y_test)[extreme].mean()) if extreme.any() else float("nan")
    out["six_ticket_wall"] = dict(
        share_extreme_99=float(extreme.mean()),
        wrong_at_99=wrong_ext,
        w_norm=float(np.linalg.norm(m6.coef_)),
    )

    # Label-starvation head-to-head: Tabular LR, Tabular GBM, EG2+L2, Jev zero-shot + Jev+Platt
    import lightgbm as lgb

    X_pool_tab, (X_test_tab,), _, _ = _tabular_features(pool_df, test_df)
    starvation = []
    for n in (25, 50, 100, 200, 400, 800):
        res_n = {k: {"auc": [], "ece": [], "brier": []} for k in ("tab_lr", "tab_gbm", "eg2_l2")}
        for rep in range(5):
            sss = StratifiedShuffleSplit(n_splits=1, train_size=n, random_state=200 + rep)
            idx, _ = next(sss.split(Z_pool, y_pool))
            # Tabular LR
            p_lr = LogisticRegression(max_iter=500).fit(X_pool_tab[idx], y_pool[idx]).predict_proba(X_test_tab)[:, 1]
            # Tabular GBM
            p_gbm = lgb.LGBMClassifier(
                n_estimators=100, learning_rate=0.05, num_leaves=15, min_child_samples=max(5, n // 20), n_jobs=1, verbose=-1, random_state=rep
            ).fit(X_pool_tab[idx], y_pool[idx]).predict_proba(X_test_tab)[:, 1]
            # EG2 + L2
            p_eg = LogisticRegressionCV(
                Cs=np.logspace(-3, 2, 10), cv=min(5, int(np.bincount(y_pool[idx]).min())), max_iter=1000
            ).fit(Z_pool[idx], y_pool[idx]).predict_proba(Z_test)[:, 1]
            for k, p in (("tab_lr", p_lr), ("tab_gbm", p_gbm), ("eg2_l2", p_eg)):
                res_n[k]["auc"].append(metrics.auc(p, y_test))
                res_n[k]["ece"].append(metrics.ece(p, y_test))
                res_n[k]["brier"].append(metrics.brier(p, y_test))
        starvation.append(dict(
            n=n,
            **{k: {m: float(np.mean(v)) for m, v in d_.items()} for k, d_ in res_n.items()},
        ))
    out["starvation"] = starvation

    if use_jev and jev.available():
        p_jev = jev.score_questions(test_df["text"].tolist(), NOLA_JEV_QUESTION)["six_month_backlog"]
        # Cross-validated Platt on Jev at n = 25, 50, 100, 200
        jev_platt_curve = []
        for n in (25, 50, 100, 150):
            eces, briers = [], []
            for rep in range(10):
                sss = StratifiedShuffleSplit(n_splits=1, train_size=n, random_state=300 + rep)
                ci, ei = next(sss.split(p_jev.reshape(-1, 1), y_test))
                cal_j = recal.Platt().fit(p_jev[ci], y_test[ci])
                pe = cal_j.predict(p_jev[ei])
                eces.append(metrics.ece(pe, y_test[ei]))
                briers.append(metrics.brier(pe, y_test[ei]))
            jev_platt_curve.append(dict(n=n, ece=float(np.mean(eces)), brier=float(np.mean(briers))))
        out["jev_311"] = dict(
            n=len(p_jev),
            raw=dict(
                auc=metrics.auc(p_jev, y_test),
                brier=metrics.brier(p_jev, y_test),
                ece10=metrics.ece(p_jev, y_test),
                mean_p=float(p_jev.mean()),
                bucket_90=bucket_audit(p_jev, y_test, 0.90),
            ),
            platt_curve=jev_platt_curve,
        )
    return out


def run_freetext_fanout(use_eg2: bool = True, use_jev: bool = True, n_rows: int = 150) -> dict:
    """Free-text spike on synthetic disaster tweets (already labeled with exact y & p_true):
    Jev vs EG2 head-to-head + 5-judgment fan-out trap (Prod p_i vs logistic combiner)."""
    synth_csv = ROOT / "data" / "synthetic" / "train.csv"
    truth_csv = ROOT / "data" / "synthetic" / "truth.csv"
    df = pd.read_csv(synth_csv)
    tr = pd.read_csv(truth_csv)
    df["p_true"] = tr["p_true"]

    # Hold out n_rows for Jev + fan-out eval, rest for EG2 training pool
    eval_df = df.sample(n=n_rows, random_state=42).reset_index(drop=True)
    pool_df = df.drop(eval_df.index, errors="ignore")
    pool_df = df[~df["id"].isin(set(eval_df["id"]))].sample(n=1000, random_state=7).reset_index(drop=True)

    y_eval = eval_df["target"].values.astype(int)
    p_true = eval_df["p_true"].values.astype(float)
    y_pool = pool_df["target"].values.astype(int)

    enc = "eg2" if use_eg2 else "lsa"
    Z_all = embed.embed(
        pool_df["text"].tolist() + eval_df["text"].tolist(),
        encoder=enc,
        prompt=embed.PROMPTS["classification"] if use_eg2 else "",
        digest=f"freetext-1150-{enc}",
    )
    Z_pool, Z_eval = Z_all[: len(pool_df)], Z_all[len(pool_df) :]

    eg2_curve = []
    for n in (25, 50, 100, 200, 400):
        aucs, eces, briers = [], [], []
        for rep in range(5):
            sss = StratifiedShuffleSplit(n_splits=1, train_size=n, random_state=400 + rep)
            idx, _ = next(sss.split(Z_pool, y_pool))
            m = LogisticRegressionCV(
                Cs=np.logspace(-3, 2, 10), cv=min(5, int(np.bincount(y_pool[idx]).min())), max_iter=1000
            ).fit(Z_pool[idx], y_pool[idx])
            pe = m.predict_proba(Z_eval)[:, 1]
            aucs.append(metrics.auc(pe, y_eval))
            eces.append(metrics.ece(pe, y_eval))
            briers.append(metrics.brier(pe, y_eval))
        eg2_curve.append(dict(n=n, auc=float(np.mean(aucs)), ece=float(np.mean(eces)), brier=float(np.mean(briers))))

    out: dict = {
        "n_eval": len(eval_df),
        "base_rate": float(y_eval.mean()),
        "oracle_auc": metrics.auc(p_true, y_eval),
        "oracle_brier": metrics.brier(p_true, y_eval),
        "eg2_curve": eg2_curve,
    }

    if use_jev and jev.available():
        ans = jev.score_questions(eval_df["text"].tolist(), FANOUT_QUESTIONS)
        p_main = ans["real_disaster"]
        micro_keys = ["literal_use", "happening_now", "physical_hazard", "news_or_eyewitness", "severe_impact"]
        P_micro = np.column_stack([ans[k] for k in micro_keys])
        p_prod = np.prod(P_micro, axis=1)

        # Out-of-fold 5-fold CV logistic combiner on logit(p_micro)
        Z_micro = metrics.logit(P_micro)
        p_stack = np.zeros(len(y_eval))
        skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=0)
        for ti, vi in skf.split(Z_micro, y_eval):
            comb = LogisticRegression(C=0.5, max_iter=500).fit(Z_micro[ti], y_eval[ti])
            p_stack[vi] = comb.predict_proba(Z_micro[vi])[:, 1]

        # Out-of-fold Platt on Jev headline
        p_main_platt = np.zeros(len(y_eval))
        for ti, vi in skf.split(p_main.reshape(-1, 1), y_eval):
            p_main_platt[vi] = recal.Platt().fit(p_main[ti], y_eval[ti]).predict(p_main[vi])

        out["jev_freetext"] = dict(
            headline_raw=dict(
                auc=metrics.auc(p_main, y_eval),
                brier=metrics.brier(p_main, y_eval),
                ece10=metrics.ece(p_main, y_eval),
                mean_p=float(p_main.mean()),
            ),
            headline_platt=dict(
                auc=metrics.auc(p_main_platt, y_eval),
                brier=metrics.brier(p_main_platt, y_eval),
                ece10=metrics.ece(p_main_platt, y_eval),
                mean_p=float(p_main_platt.mean()),
            ),
            micro_means={k: float(ans[k].mean()) for k in micro_keys},
            naive_product=dict(
                auc=metrics.auc(p_prod, y_eval),
                brier=metrics.brier(p_prod, y_eval),
                ece10=metrics.ece(p_prod, y_eval),
                mean_p=float(p_prod.mean()),
            ),
            logistic_combiner=dict(
                auc=metrics.auc(p_stack, y_eval),
                brier=metrics.brier(p_stack, y_eval),
                ece10=metrics.ece(p_stack, y_eval),
                mean_p=float(p_stack.mean()),
            ),
        )
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    ap.add_argument("--no-eg2", action="store_true")
    ap.add_argument("--no-jev", action="store_true")
    ap.add_argument("--embed-only", action="store_true", help="Pre-cache EG2 embeddings without importing lightgbm")
    ap.add_argument("--n-jev-311", type=int, default=300)
    ap.add_argument("--n-jev-freetext", type=int, default=150)
    args = ap.parse_args(argv)

    print("Loading NOLA 311 CSV...", flush=True)
    df = load_nola311(args.csv)
    print(f"Loaded {len(df)} clean 2021-2025 infrastructure rows (backlog_180d={df['backlog_180d'].mean():.3f})", flush=True)

    if args.embed_only:
        pool_df = df[df["year"].isin([2023, 2024])].sample(n=2000, random_state=42).reset_index(drop=True)
        test_df = df[df["year"] == 2025].sample(n=args.n_jev_311, random_state=7).reset_index(drop=True)
        embed.embed(
            pool_df["text"].tolist() + test_df["text"].tolist(),
            encoder="eg2",
            prompt=embed.PROMPTS["classification"],
            digest="nola311-2300-eg2",
        )
        synth_df = pd.read_csv(ROOT / "data" / "synthetic" / "train.csv")
        eval_df = synth_df.sample(n=args.n_jev_freetext, random_state=42).reset_index(drop=True)
        sp_df = synth_df[~synth_df["id"].isin(set(eval_df["id"]))].sample(n=1000, random_state=7).reset_index(drop=True)
        embed.embed(
            sp_df["text"].tolist() + eval_df["text"].tolist(),
            encoder="eg2",
            prompt=embed.PROMPTS["classification"],
            digest="freetext-1150-eg2",
        )
        print("Cached both EG2 embedding sets.", flush=True)
        return

    print("Running EG2 Cover wall & label-starvation head-to-head...", flush=True)
    starve = run_cover_and_starvation(df, use_eg2=not args.no_eg2, use_jev=not args.no_jev, n_jev=args.n_jev_311)

    print("Running free-text spike (Jev vs EG2 + 5-judgment fan-out)...", flush=True)
    freetext = run_freetext_fanout(use_eg2=not args.no_eg2, use_jev=not args.no_jev, n_rows=args.n_jev_freetext)

    print("Running temporal baselines, label budget, storm shift, and 3% audit loop...", flush=True)
    temporal = run_temporal_and_buckets(df)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    res = dict(temporal=temporal, cover_and_starvation=starve, freetext_fanout=freetext)
    (OUT_DIR / "results.json").write_text(json.dumps(res, indent=2))
    print(f"Wrote {OUT_DIR / 'results.json'}")


if __name__ == "__main__":
    main()
