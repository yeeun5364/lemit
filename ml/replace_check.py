"""v2 → v3 운영 교체 기준 판정 (#120). 메시지 원문은 출력하지 않고 지표와 건수만 낸다.

    # 실제 메시지 평가: 저장소 밖 파일, 사람이 붙인 정답, 점수를 재기 전에 기록한 해시
    python -m ml.replace_check --eval <저장소 밖>/real_eval.csv --candidate <후보 모델>.joblib \\
        --real --expected-sha256 <고정한 해시>

    # 그 밖의 평가 세트(예: 합성 ml/data/holdout_v3.csv)는 항상 참고 판정이다 (교체가 나오지 않음)
    python -m ml.replace_check --eval ml/data/holdout_v3.csv --candidate <후보 모델>.joblib

평가 CSV 형식: `text,label` (label은 ml/labels.py의 네 분류). 다른 열은 무시한다.
CSV 오류는 행 번호와 오류 종류만 출력한다. 잘못 들어간 값에 원문이 섞일 수 있기 때문이다 (PR #121 리뷰).

교체 조건 (모두 만족해야 교체, 기준은 docs/ml-v3-replacement.md)
1. 후보 macro F1 > v2 macro F1
2. 휴강·보강·일정 변경 각각에서 놓친 건수(정답이 그 분류인데 다르게 예측)가 늘지 않는다
3. 일반 문의를 일정 변경이나 보강으로 잘못 분류한 건수가 늘지 않는다

'교체' 판정은 실제 평가일 때만 나온다:
--real과 --expected-sha256을 함께 주고, 해시가 일치하고, 파일이 저장소 밖에 있을 때.
--real인데 해시가 없거나 다르거나 파일이 저장소 안에 있으면 판정하지 않고 종료한다.

보류 조건 (하나라도 해당하면 보류)
- 실제 평가로 지정하지 않음 (참고 판정)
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

REPO_DIR = Path(__file__).resolve().parent.parent
SCHEDULE_LABELS = ("CANCELLATION", "MAKEUP", "RESCHEDULE")
GENERAL_TO = ("RESCHEDULE", "MAKEUP")
MAX_P = 0.05


class EvalError(Exception):
    """평가 CSV 오류. 메시지에는 행 번호와 오류 종류만 담는다 (원문·잘못된 값은 넣지 않음)."""


def read_eval(path: Path) -> tuple[list[str], list[str]]:
    texts, labels = [], []
    try:
        with open(path, encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            # 헤더가 없으면 첫 메시지가 열 이름이 되므로 열 이름도 출력하지 않는다
            if not reader.fieldnames or not {"text", "label"} <= set(reader.fieldnames):
                raise EvalError("1행: 열 이름에 text와 label이 필요합니다")
            for i, r in enumerate(reader, start=2):
                text, label = (r.get("text") or "").strip(), (r.get("label") or "").strip()
                if not text:
                    raise EvalError(f"{i}행: 빈 문장")
                if label not in LABELS:
                    raise EvalError(f"{i}행: 알 수 없는 분류 값")
                texts.append(text)
                labels.append(label)
    except UnicodeDecodeError:
        raise EvalError("UTF-8로 읽을 수 없는 파일") from None
    except csv.Error as e:
        raise EvalError(f"CSV 형식 오류 (csv.Error, {type(e).__name__})") from None
    if not texts:
        raise EvalError("평가 문장이 없습니다")
    return texts, labels


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def check_real(path: Path, expected_sha256: str | None) -> str:
    """실제 평가 조건 확인. 문제가 있으면 EvalError, 통과하면 파일 해시를 돌려준다."""
    if not expected_sha256:
        raise EvalError("--real에는 점수를 재기 전에 기록한 --expected-sha256이 필요합니다")
    if path.resolve().is_relative_to(REPO_DIR):
        raise EvalError("실제 메시지 평가 파일은 저장소 밖에 두어야 합니다")
    actual = file_sha256(path)
    if actual != expected_sha256.strip().lower():
        raise EvalError(f"평가 세트 해시가 고정값과 다릅니다 (실제 {actual})")
    return actual


def counts(labels, pred) -> dict:
    missed = {lb: sum(1 for y, p in zip(labels, pred, strict=True) if y == lb and p != lb) for lb in LABELS}
    general_wrong = sum(1 for y, p in zip(labels, pred, strict=True) if y == "GENERAL" and p in GENERAL_TO)
    return {
        "missed": missed,
        "general_wrong": general_wrong,
        "correct": sum(y == p for y, p in zip(labels, pred, strict=True)),
    }


def compare(labels, p2, p3, f1_v2: float, f1_v3: float) -> dict:
    """두 모델 예측의 건수 비교와 교체 조건 1~3."""
    c2, c3 = counts(labels, p2), counts(labels, p3)
    fixed_by = {lb: 0 for lb in LABELS}
    broken_by = {lb: 0 for lb in LABELS}
    for y, a, b in zip(labels, p2, p3, strict=True):
        if a != y and b == y:
            fixed_by[y] += 1
        elif a == y and b != y:
            broken_by[y] += 1
    fixed, broken = sum(fixed_by.values()), sum(broken_by.values())
    cond2 = {lb: c3["missed"][lb] <= c2["missed"][lb] for lb in SCHEDULE_LABELS}
    return {
        "n": len(labels),
        "n_class": {lb: labels.count(lb) for lb in LABELS},
        "c2": c2,
        "c3": c3,
        "fixed_by": fixed_by,
        "broken_by": broken_by,
        "fixed": fixed,
        "broken": broken,
        "pval": binomtest(fixed, fixed + broken, 0.5).pvalue if fixed + broken else 1.0,
        "f1": (f1_v2, f1_v3),
        "cond1": f1_v3 > f1_v2,
        "cond2": cond2,
        "cond3": c3["general_wrong"] <= c2["general_wrong"],
    }


def decide(r: dict, real: bool, min_total: int, min_per_class: int, margin: int) -> tuple[str, list[str]]:
    """판정과 보류 사유. 실제 평가가 아니면 '교체'가 나오지 않는다."""
    all_pass = r["cond1"] and all(r["cond2"].values()) and r["cond3"]
    holds = []
    if not real:
        holds.append("실제 평가로 지정하지 않음 (참고 판정: --real, --expected-sha256 없음)")
    if r["n"] < min_total:
        holds.append(f"전체 평가 건수 {r['n']} < {min_total}")
    small = [f"{lb} {n}" for lb, n in r["n_class"].items() if n < min_per_class]
    if small:
        holds.append(f"분류별 평가 건수 {min_per_class} 미만: {', '.join(small)}")
    if all_pass and r["fixed"] - r["broken"] <= margin:
        holds.append(f"순개선 {r['fixed'] - r['broken']}건 ≤ {margin}건 (몇 건 차이로 결론이 바뀜)")
    if all_pass and r["pval"] >= MAX_P:
        holds.append(f"McNemar p = {r['pval']:.4f} ≥ {MAX_P}")
    if holds:
        return "보류", holds
    return ("교체" if all_pass else "교체하지 않음"), holds


def report(r: dict, verdict: str, holds: list[str], header: list[str]) -> None:
    ok = {True: "충족", False: "미충족"}
    c2, c3 = r["c2"], r["c3"]
    p = print
    for line in header:
        p(line)
    p("\n| 분류 | 평가 건수 | v2 놓침 | 후보 놓침 | 맞게 바뀜 | 틀리게 바뀜 |")
    p("|---|---|---|---|---|---|")
    for lb in LABELS:
        p(
            f"| {lb} | {r['n_class'][lb]} | {c2['missed'][lb]} | {c3['missed'][lb]} "
            f"| {r['fixed_by'][lb]} | {r['broken_by'][lb]} |"
        )
    p(f"| 합계 | {r['n']} | {r['n'] - c2['correct']} | {r['n'] - c3['correct']} | {r['fixed']} | {r['broken']} |")
    p("\n| 조건 | v2 | 후보 | 결과 |")
    p("|---|---|---|---|")
    p(f"| 1. macro F1이 v2보다 높다 | {r['f1'][0]:.4f} | {r['f1'][1]:.4f} | {ok[r['cond1']]} |")
    for lb in SCHEDULE_LABELS:
        p(f"| 2. {lb} 놓친 건수가 늘지 않는다 | {c2['missed'][lb]} | {c3['missed'][lb]} | {ok[r['cond2'][lb]]} |")
    p(
        f"| 3. 일반 → 일정 변경·보강 오분류가 늘지 않는다 "
        f"| {c2['general_wrong']} | {c3['general_wrong']} | {ok[r['cond3']]} |"
    )
    p(
        f"\n- 맞게 바뀜 {r['fixed']}건, 틀리게 바뀜 {r['broken']}건, 순개선 {r['fixed'] - r['broken']}건, "
        f"정확한 McNemar 양측 p = {r['pval']:.4f}"
    )
    p(f"- 보류 사유: {'; '.join(holds) if holds else '없음'}")
    p(f"\n**판정: {verdict}**")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="v2 → v3 운영 교체 기준 판정 (원문 미출력)")
    parser.add_argument("--eval", type=Path, required=True, help="평가 CSV (text,label)")
    parser.add_argument("--candidate", type=Path, required=True, help="후보 모델 joblib")
    parser.add_argument("--baseline", type=Path, help="비교 기준 모델 (기본: 커밋된 v2)")
    parser.add_argument("--real", action="store_true", help="실제 메시지 평가 (없으면 참고 판정)")
    parser.add_argument("--expected-sha256", help="점수를 재기 전에 기록한 평가 파일 해시 (--real에 필수)")
    parser.add_argument("--min-total", type=int, default=100)
    parser.add_argument("--min-per-class", type=int, default=20)
    parser.add_argument("--margin", type=int, default=2, help="순개선 건수가 이 값 이하이면 보류")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    try:
        eval_hash = check_real(args.eval, args.expected_sha256) if args.real else file_sha256(args.eval)
        texts, labels = read_eval(args.eval)
    except EvalError as e:
        print(f"오류: {args.eval.name}: {e}", file=sys.stderr)
        return 2

    base = artifact.load(args.baseline)
    cand = joblib.load(args.candidate)
    p2, p3 = list(base.pipeline.predict(texts)), list(cand.predict(texts))
    f1_v2 = evaluate(base.pipeline, texts, labels)["macro_f1"]
    f1_v3 = evaluate(cand, texts, labels)["macro_f1"]
    r = compare(labels, p2, p3, f1_v2, f1_v3)
    verdict, holds = decide(r, args.real, args.min_total, args.min_per_class, args.margin)

    kind = "실제 평가 (해시 일치)" if args.real else "참고 판정"
    report(
        r,
        verdict,
        holds,
        [
            f"- 평가 세트: {r['n']}건, SHA-256 `{eval_hash}`, {kind}",
            f"- 기준 모델: {base.version} (`{base.meta['sha256'][:12]}`)",
            f"- 후보 모델: `{artifact.sha256_of(args.candidate)[:12]}`",
        ],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
