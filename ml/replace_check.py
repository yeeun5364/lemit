"""v2 → v3 운영 교체 기준 판정 (#120). 메시지 원문은 출력하지 않고 지표와 건수만 낸다.

    # 실제 메시지 평가 세트 (저장소 밖 파일, 사람이 붙인 정답)
    python -m ml.replace_check --eval <저장소 밖>/real_eval.csv --candidate <후보 모델>.joblib

    # 합성 평가 세트로 참고 계산 (교체 판단에 쓰지 않음)
    python -m ml.replace_check --eval ml/data/holdout_v3.csv --candidate <후보 모델>.joblib --synthetic

평가 CSV 형식: `text,label` (label은 ml/labels.py의 네 분류). 다른 열은 무시한다.

교체 조건 (모두 만족해야 교체, 기준은 docs/ml-v3-replacement.md)
1. 후보 macro F1 > v2 macro F1
2. 휴강·보강·일정 변경 각각에서 놓친 건수(정답이 그 분류인데 다르게 예측)가 늘지 않는다
3. 일반 문의를 일정 변경이나 보강으로 잘못 분류한 건수가 늘지 않는다

보류 조건 (하나라도 해당하면 교체 판단을 보류)
- 실제 메시지가 아닌 평가 세트 (--synthetic)
- 평가 건수 부족: 전체 < --min-total 또는 분류별 < --min-per-class
- 몇 건 차이로 결론이 바뀜: (맞게 바뀜 − 틀리게 바뀜) ≤ --margin, 또는 정확한 McNemar 양측 p ≥ 0.05
"""

import argparse
import csv
import hashlib
import sys
from pathlib import Path

import joblib
from scipy.stats import binomtest

from ml import artifact
from ml.labels import LABELS
from ml.train import evaluate

SCHEDULE_LABELS = ("CANCELLATION", "MAKEUP", "RESCHEDULE")
GENERAL_TO = ("RESCHEDULE", "MAKEUP")


def read_eval(path: Path) -> tuple[list[str], list[str]]:
    texts, labels = [], []
    with open(path, encoding="utf-8", newline="") as f:
        for i, r in enumerate(csv.DictReader(f), start=2):
            text, label = (r.get("text") or "").strip(), (r.get("label") or "").strip()
            if not text:
                sys.exit(f"{path.name}:{i} 빈 문장")
            if label not in LABELS:
                sys.exit(f"{path.name}:{i} 알 수 없는 분류 {label!r}")  # 원문은 출력하지 않음
            texts.append(text)
            labels.append(label)
    return texts, labels


def counts(labels, pred) -> dict:
    missed = {lb: sum(1 for y, p in zip(labels, pred, strict=True) if y == lb and p != lb) for lb in LABELS}
    general_wrong = sum(1 for y, p in zip(labels, pred, strict=True) if y == "GENERAL" and p in GENERAL_TO)
    return {
        "missed": missed,
        "general_wrong": general_wrong,
        "correct": sum(y == p for y, p in zip(labels, pred, strict=True)),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="v2 → v3 운영 교체 기준 판정 (원문 미출력)")
    parser.add_argument("--eval", type=Path, required=True, help="평가 CSV (text,label)")
    parser.add_argument("--candidate", type=Path, required=True, help="후보 모델 joblib")
    parser.add_argument("--baseline", type=Path, help="비교 기준 모델 (기본: 커밋된 v2)")
    parser.add_argument("--synthetic", action="store_true", help="실제 메시지가 아닌 평가 세트 (판단 보류)")
    parser.add_argument("--min-total", type=int, default=100)
    parser.add_argument("--min-per-class", type=int, default=20)
    parser.add_argument("--margin", type=int, default=2, help="순개선 건수가 이 값 이하이면 보류")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    texts, labels = read_eval(args.eval)
    eval_hash = hashlib.sha256(args.eval.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    base = artifact.load(args.baseline)
    cand = joblib.load(args.candidate)
    p2, p3 = list(base.pipeline.predict(texts)), list(cand.predict(texts))
    m2, m3 = evaluate(base.pipeline, texts, labels), evaluate(cand, texts, labels)
    c2, c3 = counts(labels, p2), counts(labels, p3)
    n_class = {lb: labels.count(lb) for lb in LABELS}

    fixed_by = {lb: 0 for lb in LABELS}
    broken_by = {lb: 0 for lb in LABELS}
    for y, a, b in zip(labels, p2, p3, strict=True):
        if a != y and b == y:
            fixed_by[y] += 1
        elif a == y and b != y:
            broken_by[y] += 1
    fixed, broken = sum(fixed_by.values()), sum(broken_by.values())
    pval = binomtest(fixed, fixed + broken, 0.5).pvalue if fixed + broken else 1.0

    cond1 = m3["macro_f1"] > m2["macro_f1"]
    cond2 = {lb: c3["missed"][lb] <= c2["missed"][lb] for lb in SCHEDULE_LABELS}
    cond3 = c3["general_wrong"] <= c2["general_wrong"]
    all_pass = cond1 and all(cond2.values()) and cond3

    holds = []
    if args.synthetic:
        holds.append("실제 메시지가 아닌 합성 평가 세트")
    if len(texts) < args.min_total:
        holds.append(f"전체 평가 건수 {len(texts)} < {args.min_total}")
    small = [f"{lb} {n}" for lb, n in n_class.items() if n < args.min_per_class]
    if small:
        holds.append(f"분류별 평가 건수 {args.min_per_class} 미만: {', '.join(small)}")
    if all_pass and fixed - broken <= args.margin:
        holds.append(f"순개선 {fixed - broken}건 ≤ {args.margin}건 (몇 건 차이로 결론이 바뀜)")
    if all_pass and pval >= 0.05:
        holds.append(f"McNemar p = {pval:.4f} ≥ 0.05")

    if holds:
        verdict = "보류"
    elif all_pass:
        verdict = "교체"
    else:
        verdict = "교체하지 않음"

    ok = {True: "충족", False: "미충족"}
    p = print
    p(f"- 평가 세트: {len(texts)}건, SHA-256 `{eval_hash}`{' (합성)' if args.synthetic else ''}")
    p(f"- 기준 모델: {base.version} (`{base.meta['sha256'][:12]}`)")
    p(f"- 후보 모델: `{artifact.sha256_of(args.candidate)[:12]}`")
    p("\n| 분류 | 평가 건수 | v2 놓침 | 후보 놓침 | 맞게 바뀜 | 틀리게 바뀜 |")
    p("|---|---|---|---|---|---|")
    for lb in LABELS:
        p(f"| {lb} | {n_class[lb]} | {c2['missed'][lb]} | {c3['missed'][lb]} | {fixed_by[lb]} | {broken_by[lb]} |")
    p(f"| 합계 | {len(texts)} | {len(texts) - c2['correct']} | {len(texts) - c3['correct']} | {fixed} | {broken} |")
    p("\n| 조건 | v2 | 후보 | 결과 |")
    p("|---|---|---|---|")
    p(f"| 1. macro F1이 v2보다 높다 | {m2['macro_f1']:.4f} | {m3['macro_f1']:.4f} | {ok[cond1]} |")
    for lb in SCHEDULE_LABELS:
        p(f"| 2. {lb} 놓친 건수가 늘지 않는다 | {c2['missed'][lb]} | {c3['missed'][lb]} | {ok[cond2[lb]]} |")
    p(
        f"| 3. 일반 → 일정 변경·보강 오분류가 늘지 않는다 "
        f"| {c2['general_wrong']} | {c3['general_wrong']} | {ok[cond3]} |"
    )
    p(f"\n- 맞게 바뀜 {fixed}건, 틀리게 바뀜 {broken}건, 순개선 {fixed - broken}건, 정확한 McNemar 양측 p = {pval:.4f}")
    p(f"- 보류 사유: {'; '.join(holds) if holds else '없음'}")
    p(f"\n**판정: {verdict}**")
    return 0


if __name__ == "__main__":
    sys.exit(main())
