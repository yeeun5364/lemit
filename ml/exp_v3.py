"""v3 첫 실험: 학습 예문 보강만으로 나아지는지, 고정한 새 평가 세트로 v2와 비교한다 (#120).

    python -m ml.exp_v3 --out-dir /tmp/lemit-exp-v3

- 평가 세트 `ml/data/holdout_v3.csv`는 학습·튜닝에 쓰지 않는다. 파일 해시가 고정값과 다르면 실행하지 않는다.
- 후보 모델은 v2와 같은 모델·하이퍼파라미터·시드로 학습한다.
  - 기존 데이터의 학습·검증 분할(층화 80:20, 시드 42)을 v2와 똑같이 재현하고,
    학습 80%에만 보강 예문 `ml/data/aug_v3.csv`를 더한다. 검증 63건은 v2와 같아 참고 비교에 쓸 수 있다.
  - 교차검증 격자 탐색은 다시 하지 않고 v2가 고른 설정을 그대로 쓴다 (데이터 효과만 보기 위해).
- 후보 모델 파일은 --out-dir에만 저장한다. 저장소의 v2 모델 파일은 건드리지 않는다.
- 결과를 표준 출력에 마크다운으로 쓴다.
- `--baseline-only`: 보강 예문을 읽지 않고 v2 점수만 평가 세트로 잰다 (평가 세트 고정 직후 먼저 실행).
"""

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path

import joblib
from scipy.stats import binomtest
from sklearn.model_selection import train_test_split

from ml import artifact
from ml.labels import LABELS
from ml.train import DATA_PATH, RANDOM_STATE, UNSEEN_PATH, VAL_SIZE, build_pipeline, dedupe, evaluate, read_csv

ML_DIR = Path(__file__).resolve().parent
HOLDOUT_PATH = ML_DIR / "data" / "holdout_v3.csv"
AUG_PATH = ML_DIR / "data" / "aug_v3.csv"
# 평가 세트를 고정한 뒤 적은 해시. 평가 문장을 고치면 실험을 처음부터 다시 해야 한다.
HOLDOUT_SHA256 = "7772145a2156348f2b397d9559abcbc2adefa68a9d962db8891401d4856eb16c"

SIM_SENSITIVITY = 0.4  # 민감도 분석: 보강 예문과 이 값 이상 비슷한 평가 문장을 뺀 결과도 보고

V2_PARAMS = {"tfidf__analyzer": "char_wb", "tfidf__ngram_range": (1, 3), "clf__C": 10.0}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def norm(text: str) -> str:
    return " ".join(text.split())


def char_ngrams(text: str, n: int = 3) -> set[str]:
    t = norm(text).replace(" ", "")
    return {t[i : i + n] for i in range(max(len(t) - n + 1, 1))}


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def read_types(path: Path, column: str) -> list[str]:
    with open(path, encoding="utf-8", newline="") as f:
        return [r.get(column, "") for r in csv.DictReader(f)]


def train_candidate(x_train, y_train, aug):
    pipeline = build_pipeline().set_params(**V2_PARAMS)
    pipeline.fit(x_train + [t for t, _ in aug], y_train + [y for _, y in aug])
    return pipeline


def recall_table(m2: dict, m3: dict) -> list[str]:
    lines = ["| 분류 | 개수 | v2 재현율 | 후보 재현율 | 차이(건) |", "|---|---|---|---|---|"]
    for lb in LABELS:
        n = int(m2["per_class"][lb]["support"])
        r2, r3 = m2["per_class"][lb]["recall"], m3["per_class"][lb]["recall"]
        diff = round((r3 - r2) * n)
        lines.append(f"| {lb} | {n} | {r2:.4f} | {r3:.4f} | {diff:+d} |")
    return lines


def flips(texts, labels, p2, p3):
    fixed = [(t, y, a, b) for t, y, a, b in zip(texts, labels, p2, p3, strict=True) if a != y and b == y]
    broken = [(t, y, a, b) for t, y, a, b in zip(texts, labels, p2, p3, strict=True) if a == y and b != y]
    other = [(t, y, a, b) for t, y, a, b in zip(texts, labels, p2, p3, strict=True) if a != y and b != y and a != b]
    return fixed, broken, other


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="v3 첫 실험: 학습 예문 보강 후보와 v2 비교")
    parser.add_argument("--out-dir", type=Path, required=True, help="후보 모델 저장 폴더 (저장소 밖 권장)")
    parser.add_argument("--baseline-only", action="store_true", help="v2만 평가 세트로 측정 (후보 학습 전 단계)")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    holdout_hash = sha256(HOLDOUT_PATH)
    if HOLDOUT_SHA256 is not None and holdout_hash != HOLDOUT_SHA256:
        sys.exit(f"평가 세트가 고정 때와 다릅니다: {holdout_hash}")

    v2 = artifact.load()
    meta = v2.meta
    if meta["best_params"] != {"C": 10.0, "analyzer": "char_wb", "ngram_range": [1, 3]}:
        sys.exit(f"v2 설정이 예상과 다릅니다: {meta['best_params']}")

    if args.baseline_only:
        holdout = read_csv(HOLDOUT_PATH)
        m = evaluate(v2.pipeline, [t for t, _ in holdout], [y for _, y in holdout])
        print(f"평가 세트 {len(holdout)}건, SHA-256 {holdout_hash}")
        print(f"v2 정확도 {m['accuracy']} macro F1 {m['macro_f1']} 오답 {len(m['misclassified'])}건")
        for lb in LABELS:
            r = m["per_class"][lb]
            print(f"  {lb:<13} 재현율 {r['recall']:.4f} ({int(round(r['recall'] * r['support']))}/{int(r['support'])})")
        return 0

    # 1) v2와 같은 분할 재현
    rows, _ = dedupe(read_csv(DATA_PATH))
    texts, labels = [t for t, _ in rows], [y for _, y in rows]
    x_train, x_val, y_train, y_val = train_test_split(
        texts, labels, test_size=VAL_SIZE, stratify=labels, random_state=RANDOM_STATE
    )
    if [[t, y] for t, y in zip(x_val, y_val, strict=True)] != meta["val_samples"]:
        sys.exit("검증 분할이 v2 기록과 다릅니다")

    # 2) 보강 예문 확인: 기존 데이터·검증·확인용·평가 세트와 같은 문장이 없어야 한다
    aug = read_csv(AUG_PATH)
    unseen = read_csv(UNSEEN_PATH)
    holdout = read_csv(HOLDOUT_PATH)
    existing = {norm(t) for t in texts} | {norm(t) for t, _ in unseen}
    for name, data in (("보강 예문", aug), ("평가 세트", holdout)):
        dup = [t for t, _ in data if norm(t) in existing]
        if dup:
            sys.exit(f"{name}에 기존 문장과 같은 문장: {dup}")
    if {norm(t) for t, _ in aug} & {norm(t) for t, _ in holdout}:
        sys.exit("보강 예문과 평가 세트에 같은 문장이 있습니다")

    # 3) 후보 학습 (평가 세트는 여기까지 쓰지 않음)
    candidate = train_candidate(x_train, y_train, aug)
    out = args.out_dir
    out.mkdir(parents=True, exist_ok=True)
    model_path = out / "candidate_v3_exp1.joblib"
    joblib.dump(candidate, model_path, compress=3)

    # 4) 평가
    h_texts, h_labels = [t for t, _ in holdout], [y for _, y in holdout]
    h_types = read_types(HOLDOUT_PATH, "type")
    result = {}
    for key, (xs, ys) in {
        "holdout": (h_texts, h_labels),
        "val": (x_val, y_val),
        "unseen": ([t for t, _ in unseen], [y for _, y in unseen]),
    }.items():
        result[key] = (evaluate(v2.pipeline, xs, ys), evaluate(candidate, xs, ys), xs, ys)

    m2, m3, xs, ys = result["holdout"]
    p2, p3 = v2.pipeline.predict(xs), candidate.predict(xs)
    fixed, broken, other = flips(xs, ys, p2, p3)
    f1_up = m3["macro_f1"] > m2["macro_f1"]
    recall_ok = all(m3["per_class"][lb]["recall"] >= m2["per_class"][lb]["recall"] for lb in LABELS)
    n_correct2, n_correct3 = len(xs) - len(m2["misclassified"]), len(xs) - len(m3["misclassified"])

    aug_dist = {lb: sum(1 for _, y in aug if y == lb) for lb in LABELS}
    h_dist = {lb: sum(1 for y in h_labels if y == lb) for lb in LABELS}

    sims = []
    aug_grams = [(t, char_ngrams(t)) for t, _ in aug]
    for t in h_texts:
        g = char_ngrams(t)
        best = max(aug_grams, key=lambda a: jaccard(g, a[1]))
        sims.append((round(jaccard(g, best[1]), 3), t, best[0]))
    sims.sort(reverse=True)

    p = print
    p("## 실행 정보\n")
    p(f"- 평가 세트 `ml/data/holdout_v3.csv`: {len(holdout)}건 {h_dist}, SHA-256 `{holdout_hash}`")
    p(f"- 보강 예문 `ml/data/aug_v3.csv`: {len(aug)}건 {aug_dist}, SHA-256 `{sha256(AUG_PATH)}`")
    p(f"- 기존 데이터 SHA-256 `{sha256(DATA_PATH)}` (v2 기록 `{meta['data']['sha256']}`)")
    p(f"- 후보 학습 데이터: v2 학습 분할 {len(x_train)}건 + 보강 {len(aug)}건 = {len(x_train) + len(aug)}건")
    p(f"- 설정(v2와 동일): {V2_PARAMS}, random_state={RANDOM_STATE}, class_weight=balanced, sublinear_tf=True")
    p(f"- v2 모델 SHA-256 `{meta['sha256']}`")
    p(f"- 후보 모델 SHA-256 `{artifact.sha256_of(model_path)}` (저장소에 올리지 않음)")
    p("\n## 평가 세트 결과\n")
    p("| 지표 | v2 | 후보 | 차이 |")
    p("|---|---|---|---|")
    p(f"| 맞힌 건수 | {n_correct2}/{len(xs)} | {n_correct3}/{len(xs)} | {n_correct3 - n_correct2:+d}건 |")
    for k, name in (("accuracy", "정확도"), ("macro_f1", "macro F1")):
        p(f"| {name} | {m2[k]:.4f} | {m3[k]:.4f} | {m3[k] - m2[k]:+.4f} |")
    p("\n분류별 재현율\n")
    p("\n".join(recall_table(m2, m3)))
    p("\nv2 대비 예측 변화\n")
    p(f"- 맞게 바뀜(v2 오답 → 후보 정답): {len(fixed)}건")
    p(f"- 틀리게 바뀜(v2 정답 → 후보 오답): {len(broken)}건")
    p(f"- 둘 다 틀렸지만 예측이 바뀜: {len(other)}건")
    verdict = "개선 후보" if f1_up and recall_ok else "개선 후보 아님"
    yn = {True: "예", False: "아니오"}
    p(f"\n**판정: {verdict}** (macro F1 상승 {yn[f1_up]}, 분류별 재현율 하락 없음 {yn[recall_ok]})")
    n_flip = len(fixed) + len(broken)
    if n_flip:
        pval = binomtest(len(fixed), n_flip, 0.5).pvalue
        p(f"\n- 정확한 McNemar 검정(맞게 {len(fixed)} vs 틀리게 {len(broken)}): 양측 p = {pval:.4f}")

    # 민감도: 보강 예문과 글자 3-gram Jaccard 0.4 이상인 평가 문장을 뺀 결과
    near = {t for s, t, _ in sims if s >= SIM_SENSITIVITY}
    keep = [i for i, t in enumerate(xs) if t not in near]
    k_x, k_y = [xs[i] for i in keep], [ys[i] for i in keep]
    s2, s3 = evaluate(v2.pipeline, k_x, k_y), evaluate(candidate, k_x, k_y)
    p(f"\n민감도: 보강 예문과 유사도 ≥ {SIM_SENSITIVITY}인 평가 문장 {len(near)}건을 뺀 {len(keep)}건\n")
    p(f"- macro F1 v2 {s2['macro_f1']:.4f} → 후보 {s3['macro_f1']:.4f} ({s3['macro_f1'] - s2['macro_f1']:+.4f})")
    p(f"- 맞힌 건수 v2 {len(keep) - len(s2['misclassified'])} → 후보 {len(keep) - len(s3['misclassified'])}")
    for t in sorted(near):
        p(f"- 제외: {t}")

    sections = (("맞게 바뀐 문장", fixed), ("틀리게 바뀐 문장", broken), ("둘 다 틀렸고 예측이 바뀐 문장", other))
    for title, items in sections:
        if items:
            p(f"\n{title}\n")
            p("| 문장 | 정답 | v2 | 후보 |")
            p("|---|---|---|---|")
            for t, y, a, b in items:
                p(f"| {t} | {y} | {a} | {b} |")

    p("\n평가 세트 유형별 정답 수 (v2 → 후보)\n")
    p("| 유형 | 건수 | v2 | 후보 |")
    p("|---|---|---|---|")
    for ty in sorted(set(h_types)):
        idx = [i for i, x in enumerate(h_types) if x == ty]
        c2 = sum(p2[i] == ys[i] for i in idx)
        c3 = sum(p3[i] == ys[i] for i in idx)
        p(f"| {ty} | {len(idx)} | {c2} | {c3} |")

    p("\n남은 오답 (후보 기준)\n")
    p("| 문장 | 정답 | v2 | 후보 | 후보 확신도 |")
    p("|---|---|---|---|---|")
    for x in m3["misclassified"]:
        i = xs.index(x["text"])
        p(f"| {x['text']} | {x['true']} | {p2[i]} | {x['pred']} | {x['confidence']} |")

    p("\n## 참고: 기존 검증 63건·확인용 60건 (v2 선택에 쓰였거나 이미 본 세트)\n")
    p("| 세트 | v2 macro F1 | 후보 macro F1 | v2 맞힌 수 | 후보 맞힌 수 |")
    p("|---|---|---|---|---|")
    for key, name in (("val", "검증 63"), ("unseen", "확인용 60")):
        a, b, xx, _ = result[key]
        p(
            f"| {name} | {a['macro_f1']:.4f} | {b['macro_f1']:.4f} | {len(xx) - len(a['misclassified'])} "
            f"| {len(xx) - len(b['misclassified'])} |"
        )

    p("\n## 누출 점검: 평가 문장과 가장 비슷한 보강 예문 (글자 3-gram Jaccard 상위 5)\n")
    p("| 유사도 | 평가 문장 | 보강 예문 |")
    p("|---|---|---|")
    for s, t, a in sims[:5]:
        p(f"| {s} | {t} | {a} |")

    (out / "result.json").write_text(
        json.dumps(
            {
                "holdout_sha256": holdout_hash,
                "v2": {k: m2[k] for k in ("accuracy", "macro_f1")},
                "candidate": {k: m3[k] for k in ("accuracy", "macro_f1")},
                "recall": {lb: [m2["per_class"][lb]["recall"], m3["per_class"][lb]["recall"]] for lb in LABELS},
                "fixed": len(fixed),
                "broken": len(broken),
                "verdict": verdict,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
