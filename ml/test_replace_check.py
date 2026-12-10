"""ml.replace_check 테스트 (PR #121 리뷰): 실제 평가로 지정해야만 '교체', 오류 출력에 원문·잘못된 값 없음."""

import contextlib
import csv
import hashlib
import io
import shutil
import tempfile
from pathlib import Path
from unittest import TestCase

from ml import replace_check as rc

HOLDOUT = rc.REPO_DIR / "ml" / "data" / "holdout_v3.csv"
V2_MODEL = rc.REPO_DIR / "ml" / "artifacts" / "message_classifier.joblib"
SECRET = "비밀 원문 예시 문장 010"


def all_pass_stats():
    """조건 1~3을 모두 충족하고 순개선이 충분한 비교 결과 (분류별 30건)."""
    labels = [lb for lb in rc.LABELS for _ in range(30)]
    p2 = list(labels)
    for i in range(0, 120, 12):  # v2는 분류마다 몇 건씩 틀림
        p2[i] = "GENERAL" if labels[i] != "GENERAL" else "CANCELLATION"
    p3 = list(labels)  # 후보는 모두 맞힘
    return rc.compare(labels, p2, p3, f1_v2=0.9, f1_v3=1.0)


def run(argv) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rc.main(argv)
    return code, out.getvalue(), err.getvalue()


class DecideTests(TestCase):
    def test_reference_never_replaces(self):
        r = all_pass_stats()
        verdict, holds = rc.decide(r, real=False, min_total=100, min_per_class=20, margin=2)
        self.assertEqual(verdict, "보류")
        self.assertTrue(any("실제 평가로 지정하지 않음" in h for h in holds))

    def test_real_replaces_when_all_pass(self):
        verdict, holds = rc.decide(all_pass_stats(), real=True, min_total=100, min_per_class=20, margin=2)
        self.assertEqual((verdict, holds), ("교체", []))

    def test_small_margin_holds(self):
        verdict, holds = rc.decide(all_pass_stats(), real=True, min_total=100, min_per_class=20, margin=10)
        self.assertEqual(verdict, "보류")
        self.assertTrue(any("순개선" in h for h in holds))


class CliTests(TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.copied = self.tmp / "copied_holdout.csv"
        shutil.copy(HOLDOUT, self.copied)
        # 저장소에 없는 문장으로 만든 실제 평가 대역 (합성 문장 뒤에 표시를 붙여 저장소 문장과 겹치지 않게 함)
        self.outside = self.tmp / "real_eval.csv"
        self.outside.write_text(self.rewritten(), encoding="utf-8", newline="")

    @staticmethod
    def rewritten(newline: str = "\n") -> str:
        with open(HOLDOUT, encoding="utf-8", newline="") as f:
            rows = [(r["text"] + " (실제 평가 대역)", r["label"]) for r in csv.DictReader(f)]
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator=newline)
        writer.writerow(["text", "label"])
        writer.writerows(rows)
        return buf.getvalue()

    def test_repo_holdout_without_real_is_reference(self):
        code, out, _ = run(["--eval", str(HOLDOUT), "--candidate", str(V2_MODEL)])
        self.assertEqual(code, 0)
        self.assertIn("참고 판정", out)
        self.assertIn("**판정: 보류**", out)

    def test_real_requires_hash(self):
        code, out, err = run(["--eval", str(self.outside), "--candidate", str(V2_MODEL), "--real"])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--expected-sha256", err)

    def test_missing_eval_file(self):
        missing = self.tmp / "missing.csv"
        for extra in ([], ["--real", "--expected-sha256", "0" * 64]):
            code, out, err = run(["--eval", str(missing), "--candidate", str(V2_MODEL), *extra])
            self.assertEqual((code, out), (2, ""))
            self.assertIn("평가 파일이 없습니다", err)
            self.assertNotIn("Traceback", err)

    def test_real_rejects_file_inside_repo(self):
        h = rc.file_sha256(HOLDOUT)
        code, out, err = run(["--eval", str(HOLDOUT), "--candidate", str(V2_MODEL), "--real", "--expected-sha256", h])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("저장소 밖", err)

    def test_real_rejects_hash_mismatch(self):
        code, out, err = run(
            ["--eval", str(self.outside), "--candidate", str(V2_MODEL), "--real", "--expected-sha256", "0" * 64]
        )
        self.assertEqual((code, out), (2, ""))
        self.assertIn("해시가 고정값과 다릅니다", err)
        # 실제 해시는 출력하지 않는다 (복사해 다시 실행하는 것을 막음)
        self.assertNotIn(rc.file_sha256(self.outside), err)

    def test_real_rejects_copied_synthetic_set(self):
        h = rc.file_sha256(self.copied)
        argv = ["--eval", str(self.copied), "--candidate", str(V2_MODEL), "--real", "--expected-sha256", h]
        code, out, err = run(argv)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("같은 문장 116건", err)

    def test_real_rejects_loose_thresholds(self):
        h = rc.file_sha256(self.outside)
        base = ["--eval", str(self.outside), "--candidate", str(V2_MODEL), "--real", "--expected-sha256", h]
        for extra in (["--min-total", "99"], ["--min-per-class", "1"], ["--margin", "0"]):
            with self.subTest(extra=extra):
                code, out, err = run(base + extra)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("문서 기준보다 느슨하게", err)

    def test_hash_matches_shasum_for_crlf_file(self):
        path = self.tmp / "crlf.csv"
        path.write_bytes(self.rewritten("\r\n").encode("utf-8"))
        h = hashlib.sha256(path.read_bytes()).hexdigest()  # shasum -a 256과 같은 값
        self.assertEqual(rc.file_sha256(path), h)
        code, out, _ = run(["--eval", str(path), "--candidate", str(V2_MODEL), "--real", "--expected-sha256", h])
        self.assertEqual(code, 0)
        self.assertIn("실제 평가 (해시 일치)", out)

    def test_real_with_matching_hash_runs(self):
        h = rc.file_sha256(self.outside)
        code, out, _ = run(
            ["--eval", str(self.outside), "--candidate", str(V2_MODEL), "--real", "--expected-sha256", h]
        )
        self.assertEqual(code, 0)
        self.assertIn("실제 평가 (해시 일치)", out)
        # 같은 모델끼리 비교하면 macro F1이 오르지 않으므로 교체하지 않음
        self.assertIn("**판정: 교체하지 않음**", out)


class ReadEvalErrorTests(TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def write(self, content: str) -> Path:
        path = self.tmp / "eval.csv"
        path.write_text(content, encoding="utf-8")
        return path

    def assert_error_hides(self, path: Path, *, row: str):
        with self.assertRaises(rc.EvalError) as ctx:
            rc.read_eval(path)
        msg = str(ctx.exception)
        self.assertIn(row, msg)
        self.assertNotIn(SECRET, msg)
        code, out, err = run(["--eval", str(path), "--candidate", str(V2_MODEL)])
        self.assertEqual(code, 2)
        self.assertNotIn(SECRET, out + err)

    def test_invalid_label_value_not_printed(self):
        path = self.write(f"text,label\n오늘 쉴게요,CANCELLATION\n다른 문장,{SECRET}\n")
        self.assert_error_hides(path, row="3행")

    def test_swapped_columns_not_printed(self):
        path = self.write(f"text,label\nGENERAL,{SECRET}\n")
        self.assert_error_hides(path, row="2행")

    def test_missing_header_not_printed(self):
        path = self.write(f"{SECRET},CANCELLATION\n")
        self.assert_error_hides(path, row="1행")

    def test_non_utf8(self):
        path = self.tmp / "eval.csv"
        path.write_bytes("text,label\n비밀,GENERAL\n".encode("cp949"))
        with self.assertRaises(rc.EvalError) as ctx:
            rc.read_eval(path)
        self.assertIn("UTF-8", str(ctx.exception))
