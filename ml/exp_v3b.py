"""v3 두 번째 실험: 일반 메시지 약점을 겨냥한 보강 예문을 더하고, 새로 고정한 평가 세트로 비교한다 (#120).

    python -m ml.exp_v3b --out-dir /tmp/lemit-exp-v3b --baseline-only   # 보강 예문 없이 v2·1차 후보만 측정
    python -m ml.exp_v3b --out-dir /tmp/lemit-exp-v3b                   # 2차 후보 학습 + 비교

- 왜 새 평가 세트인가: 1차 평가 세트(`holdout_v3.csv`)는 1차 실험에서 남은 오답까지 봤고,
  이번 보강 예문은 그 오답 유형(일정 확인 질문, 규정 질문)을 겨냥한다. 같은 세트로 채점하면 점수가 부풀므로
  어느 보강 예문도 보지 않은 작성자가 쓴 `holdout_v3b.csv`를 주 평가 세트로 쓴다. 1차 세트 결과는 참고로만 낸다.
- 모델 세 개를 비교한다. 모두 v2와 같은 모델·하이퍼파라미터·시드, 같은 학습 분할(248건)에서 출발한다.
  - v2: 저장소의 운영 모델
  - 1차 후보: 학습 분할 + `aug_v3.csv` (1차 실험과 같은 모델, SHA-256으로 확인)
  - 2차 후보: 학습 분할 + `aug_v3.csv` + `aug_v3b.csv`
- 판정은 1차 실험과 같은 거르기 기준이다 (macro F1 상승, 네 분류 재현율 하락 없음). 운영 교체 판정이 아니다.
  교체는 `docs/ml-v3-replacement.md`의 조건(`ml.replace_check`, 실제 메시지)만 따른다.
- 후보 모델 파일은 --out-dir에만 저장한다.
"""

import argparse
import json
import sys
from pathlib import Path

import joblib
from scipy.stats import binomtest
from sklearn.model_selection import train_test_split

from ml import artifact
from ml.exp_v3 import (
    AUG_PATH,
    HOLDOUT_PATH,
    HOLDOUT_SHA256,
    V2_PARAMS,
    char_ngrams,
    flips,
    jaccard,
    norm,
    read_types,
    sha256,
    train_candidate,
)
from ml.labels import LABELS
from ml.train import DATA_PATH, RANDOM_STATE, UNSEEN_PATH, VAL_SIZE, dedupe, evaluate, read_csv

ML_DIR = Path(__file__).resolve().parent
HOLDOUT_B_PATH = ML_DIR / "data" / "holdout_v3b.csv"
AUG_B_PATH = ML_DIR / "data" / "aug_v3b.csv"
# 평가 세트를 고정한 뒤 적은 해시. 평가 문장을 고치면 실험을 처음부터 다시 해야 한다.
HOLDOUT_B_SHA256 = "8fa9e65a9b5d28ac6117badbeeb88636a626c8b30319ea7ae5410fc3f2989667"
# 1차 실험 후보 모델 해시 (docs/ml-v3-exp1.md). 같은 환경이면 같은 모델이 다시 만들어져야 한다.
CAND1_SHA256_PREFIX = "6b6feb43"

SIM_SENSITIVITY = 0.4
REQUESTS = ("RESCHEDULE", "MAKEUP")  # 일반 문의를 이쪽으로 잘못 보내는 건수를 따로 본다 (교체 조건 3과 같은 정의)


def general_to_request(labels, pred) -> int:
    return sum(1 for y, p in zip(labels, pred, strict=True) if y == "GENERAL" and p in REQUESTS)


def missed(labels, pred, lb) -> int:
    return sum(1 for y, p in zip(labels, pred, strict=True) if y == lb and p != lb)


def score_line(name, m, n) -> str:
    return f"| {name} | {n - len(m['misclassified'])}/{n} | {m['accuracy']:.4f} | {m['macro_f1']:.4f} |"


def compare_block(p, title, xs, ys, base_name, base_pred, base_m, new_name, new_pred, new_m) -> dict:
    fixed, broken, other = flips(xs, ys, base_pred, new_pred)
    f1_up = new_m["macro_f1"] > base_m["macro_f1"]
    recall_ok = all(new_m["per_class"][lb]["recall"] >= base_m["per_class"][lb]["recall"] for lb in LABELS)
    n_flip = len(fixed) + len(broken)
    pval = binomtest(len(fixed), n_flip, 0.5).pvalue if n_flip else 1.0
    verdict = "개선 후보" if f1_up and recall_ok else "개선 후보 아님"
    p(f"\n### {title}: {base_name} → {new_name}\n")
    p(f"- macro F1 {base_m['macro_f1']:.4f} → {new_m['macro_f1']:.4f} ({new_m['macro_f1'] - base_m['macro_f1']:+.4f})")
    p(f"- 맞게 바뀜 {len(fixed)}건, 틀리게 바뀜 {len(broken)}건, 둘 다 틀렸고 예측이 바뀜 {len(other)}건")
    p(f"- 정확한 McNemar 양측 p = {pval:.4f}")
    yn = {True: "예", False: "아니오"}
    p(f"- **판정: {verdict}** (macro F1 상승 {yn[f1_up]}, 네 분류 재현율 하락 없음 {yn[recall_ok]})")
    sections = (("맞게 바뀐 문장", fixed), ("틀리게 바뀐 문장", broken), ("둘 다 틀렸고 예측이 바뀐 문장", other))
    for name, items in sections:
        if items:
            p(f"\n{name}\n")
            p(f"| 문장 | 정답 | {base_name} | {new_name} |")
            p("|---|---|---|---|")
            for t, y, a, b in items:
                p(f"| {t} | {y} | {a} | {b} |")
    return {"fixed": len(fixed), "broken": len(broken), "p": round(pval, 4), "verdict": verdict}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="v3 두 번째 실험: 일반 메시지 보강 후보 비교")
    parser.add_argument("--out-dir", type=Path, required=True, help="후보 모델 저장 폴더 (저장소 밖 권장)")
    parser.add_argument("--baseline-only", action="store_true", help="2차 보강 예문 없이 v2·1차 후보만 측정")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = print

    hb_hash = sha256(HOLDOUT_B_PATH)
    if HOLDOUT_B_SHA256 is not None and hb_hash != HOLDOUT_B_SHA256:
        sys.exit(f"새 평가 세트가 고정 때와 다릅니다: {hb_hash}")
    if sha256(HOLDOUT_PATH) != HOLDOUT_SHA256:
        sys.exit("1차 평가 세트가 고정 때와 다릅니다")

    v2 = artifact.load()
    meta = v2.meta
    if meta["best_params"] != {"C": 10.0, "analyzer": "char_wb", "ngram_range": [1, 3]}:
        sys.exit(f"v2 설정이 예상과 다릅니다: {meta['best_params']}")

    # 1) v2와 같은 분할 재현
    rows, _ = dedupe(read_csv(DATA_PATH))
    texts, labels = [t for t, _ in rows], [y for _, y in rows]
    x_train, x_val, y_train, y_val = train_test_split(
        texts, labels, test_size=VAL_SIZE, stratify=labels, random_state=RANDOM_STATE
    )
    if [[t, y] for t, y in zip(x_val, y_val, strict=True)] != meta["val_samples"]:
        sys.exit("검증 분할이 v2 기록과 다릅니다")

    # 2) 겹침 점검: 새 평가 세트는 기존 모든 문장과, 2차 보강 예문은 모든 평가·학습 문장과 달라야 한다
    unseen = read_csv(UNSEEN_PATH)
    aug1 = read_csv(AUG_PATH)
    holdout = read_csv(HOLDOUT_PATH)
    holdout_b = read_csv(HOLDOUT_B_PATH)
    known = {norm(t) for t in texts} | {norm(t) for data in (unseen, aug1, holdout) for t, _ in data}
    dup = [t for t, _ in holdout_b if norm(t) in known]
    if dup:
        sys.exit(f"새 평가 세트에 기존 문장과 같은 문장 {len(dup)}건")

    out = args.out_dir
    out.mkdir(parents=True, exist_ok=True)
    cand1 = train_candidate(x_train, y_train, aug1)
    cand1_path = out / "candidate_v3_exp1.joblib"
    joblib.dump(cand1, cand1_path, compress=3)
    cand1_hash = artifact.sha256_of(cand1_path)
    if not cand1_hash.startswith(CAND1_SHA256_PREFIX):
        p(f"주의: 1차 후보 해시가 1차 실험 기록과 다릅니다 ({cand1_hash[:12]}). 실행 환경 버전을 확인하세요.\n")

    hb_x, hb_y = [t for t, _ in holdout_b], [y for _, y in holdout_b]
    hb_dist = {lb: hb_y.count(lb) for lb in LABELS}

    if args.baseline_only:
        p(f"새 평가 세트 {len(hb_x)}건 {hb_dist}, SHA-256 {hb_hash}")
        for name, model in (("v2", v2.pipeline), ("1차 후보", cand1)):
            m = evaluate(model, hb_x, hb_y)
            pred = model.predict(hb_x)
            p(f"\n{name}: 정확도 {m['accuracy']} macro F1 {m['macro_f1']} 오답 {len(m['misclassified'])}건")
            for lb in LABELS:
                r = m["per_class"][lb]
                p(f"  {lb:<13} 재현율 {r['recall']:.4f} ({int(round(r['recall'] * r['support']))}/{int(r['support'])})")
            p(f"  일반 → 일정 변경·보강 오분류 {general_to_request(hb_y, pred)}건")
        return 0

    aug2 = read_csv(AUG_B_PATH)
    known2 = known | {norm(t) for t in hb_x}
    dup = [t for t, _ in aug2 if norm(t) in known2]
    if dup:
        sys.exit(f"2차 보강 예문에 기존·평가 문장과 같은 문장 {len(dup)}건")

    # 3) 2차 후보 학습 (평가 세트는 여기까지 쓰지 않음)
    cand2 = train_candidate(x_train, y_train, aug1 + aug2)
    cand2_path = out / "candidate_v3_exp2.joblib"
    joblib.dump(cand2, cand2_path, compress=3)

    models = {"v2": v2.pipeline, "1차 후보": cand1, "2차 후보": cand2}
    sets = {
        "새 평가 세트 holdout_v3b (주)": (hb_x, hb_y),
        "1차 평가 세트 holdout_v3 (참고, 이미 본 세트)": ([t for t, _ in holdout], [y for _, y in holdout]),
        "기존 검증 63 (참고)": (x_val, y_val),
        "확인용 60 (참고)": ([t for t, _ in unseen], [y for _, y in unseen]),
    }
    res = {s: {n: (evaluate(m, xs, ys), m.predict(xs)) for n, m in models.items()} for s, (xs, ys) in sets.items()}

    aug2_dist = {lb: sum(1 for _, y in aug2 if y == lb) for lb in LABELS}
    p("## 실행 정보\n")
    p(f"- 새 평가 세트 `ml/data/holdout_v3b.csv`: {len(hb_x)}건 {hb_dist}, SHA-256 `{hb_hash}`")
    p(f"- 2차 보강 예문 `ml/data/aug_v3b.csv`: {len(aug2)}건 {aug2_dist}, SHA-256 `{sha256(AUG_B_PATH)}`")
    p(f"- 학습 데이터: 1차 후보 {len(x_train)}+{len(aug1)}건, 2차 후보 {len(x_train)}+{len(aug1)}+{len(aug2)}건")
    p(f"- 설정(v2와 동일): {V2_PARAMS}, random_state={RANDOM_STATE}")
    p(f"- 모델 SHA-256: v2 `{meta['sha256'][:12]}`, 1차 후보 `{cand1_hash[:12]}`, ")
    p(f"  2차 후보 `{artifact.sha256_of(cand2_path)[:12]}` (후보는 저장소에 올리지 않음)")

    p("\n## 세트별 점수\n")
    for s, (xs, _ys) in sets.items():
        p(f"\n### {s}\n")
        p("| 모델 | 맞힌 건수 | 정확도 | macro F1 |")
        p("|---|---|---|---|")
        for n in models:
            p(score_line(n, res[s][n][0], len(xs)))

    xs, ys = sets["새 평가 세트 holdout_v3b (주)"]
    r = res["새 평가 세트 holdout_v3b (주)"]
    p("\n## 새 평가 세트 상세\n")
    p("| 분류 | 건수 | v2 놓침 | 1차 놓침 | 2차 놓침 |")
    p("|---|---|---|---|---|")
    for lb in LABELS:
        p(f"| {lb} | {hb_dist[lb]} | " + " | ".join(str(missed(ys, r[n][1], lb)) for n in models) + " |")
    p("| 일반 → 일정 변경·보강 오분류 | | " + " | ".join(str(general_to_request(ys, r[n][1])) for n in models) + " |")

    types = read_types(HOLDOUT_B_PATH, "type")
    p("\n유형별 맞힌 수\n")
    p("| 유형 | 건수 | v2 | 1차 | 2차 |")
    p("|---|---|---|---|---|")
    for ty in sorted(set(types)):
        idx = [i for i, x in enumerate(types) if x == ty]
        p(f"| {ty} | {len(idx)} | " + " | ".join(str(sum(r[n][1][i] == ys[i] for i in idx)) for n in models) + " |")

    summary = {}
    for base in ("v2", "1차 후보"):
        summary[base] = compare_block(
            p, "새 평가 세트", xs, ys, base, r[base][1], r[base][0], "2차 후보", r["2차 후보"][1], r["2차 후보"][0]
        )

    # 민감도: 2차 보강 예문과 비슷한 평가 문장을 뺀 결과
    grams = [char_ngrams(t) for t, _ in aug2]
    sims = sorted(((max(jaccard(char_ngrams(t), g) for g in grams), t) for t in xs), reverse=True)
    near = {t for s, t in sims if s >= SIM_SENSITIVITY}
    keep = [i for i, t in enumerate(xs) if t not in near]
    kx, ky = [xs[i] for i in keep], [ys[i] for i in keep]
    p(f"\n민감도: 2차 보강 예문과 유사도 ≥ {SIM_SENSITIVITY}인 평가 문장 {len(near)}건을 뺀 {len(keep)}건\n")
    for n, m in models.items():
        p(f"- {n} macro F1 {evaluate(m, kx, ky)['macro_f1']:.4f}")
    p("\n누출 점검: 2차 보강 예문과 가장 비슷한 평가 문장 유사도 상위 5: " + ", ".join(f"{s:.3f}" for s, _ in sims[:5]))

    p("\n남은 오답 (2차 후보 기준)\n")
    p("| 문장 | 정답 | v2 | 1차 | 2차 |")
    p("|---|---|---|---|---|")
    for i, (t, y) in enumerate(zip(xs, ys, strict=True)):
        if r["2차 후보"][1][i] != y:
            p(f"| {t} | {y} | {r['v2'][1][i]} | {r['1차 후보'][1][i]} | {r['2차 후보'][1][i]} |")

    (out / "result.json").write_text(
        json.dumps(
            {
                "holdout_b_sha256": hb_hash,
                "macro_f1": {s: {n: res[s][n][0]["macro_f1"] for n in models} for s in sets},
                "vs": summary,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
