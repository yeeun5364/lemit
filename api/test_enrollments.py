"""레슨권·잔여 회차 조회 API GET /api/v1/enrollments/, /api/v1/enrollments/{id}/ (#105)."""

import datetime

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import User
from api import scopes
from api.test_auth import ApiTestCase, make_key
from lessons.models import Enrollment, LessonSession
from lessons.services import scheduled_over_remaining
from students.models import Student

LIST = "/api/v1/enrollments/"
FIELDS = {
    "id",
    "student",
    "title",
    "status",
    "status_display",
    "start_date",
    "total_count",
    "used_count",
    "remaining_count",
    "overflow_count",
    "remaining_state",
    "scheduled_count",
}
TZ = timezone.get_fixed_timezone(9 * 60)
DAY = datetime.date(2026, 12, 1)


def detail(pk):
    return f"/api/v1/enrollments/{pk}/"


class EnrollmentApiTestCase(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.raw, _ = make_key(self.teacher, [scopes.READ])
        self.minji = Student.objects.create(teacher=self.teacher, name="김민지")
        self.dahye = Student.objects.create(teacher=self.teacher, name="이다혜", is_active=False)
        # 피아노 8회: 완료 2(보강 1 포함) + 차감 결석 1 + 미차감 결석 1 + 휴강 1 + 예정 2 → 진행 3, 잔여 5, 예정 2
        self.piano = self.enrollment(self.minji, "피아노 8회", 8, DAY)
        cancelled = self.session(self.piano, 0, status="cancelled", reason="병원 진료")
        self.session(self.piano, 1, status="completed")
        self.session(self.piano, 2, status="completed", makeup_for=cancelled)
        self.session(self.piano, 3, status="absent", absence_deducted=True)
        self.session(self.piano, 4, status="absent")
        self.session(self.piano, 5)
        self.session(self.piano, 6)
        # 화성학 2회: 완료 2 → 잔여 0(소진), 예정 1 → 잔여를 넘는 일정
        self.theory = self.enrollment(self.minji, "화성학 2회", 2, DAY + datetime.timedelta(days=7))
        for i in range(2):
            self.session(self.theory, 10 + i, status="completed")
        self.session(self.theory, 12)
        # 지난 레슨권(종료): 4회인데 5회 진행 → 잔여 0, 초과 1
        self.old = self.enrollment(self.minji, "피아노 4회", 4, DAY - datetime.timedelta(days=60), status="ended")
        for i in range(5):
            self.session(self.old, -50 + i, status="completed")
        # 보관 수강생의 레슨권: 4회 중 2회 완료 → 잔여 2(low)
        self.violin = self.enrollment(self.dahye, "바이올린 4회", 4, DAY)
        for i in range(2):
            self.session(self.violin, 20 + i, status="completed")
        other_teacher = User.objects.create_user(email="o@example.com", password="pw-2026-lemit!", name="박강사")
        self.other_student = Student.objects.create(teacher=other_teacher, name="김타인")
        self.others = self.enrollment(self.other_student, "첼로", 4, DAY, memo="타인 메모")

    def enrollment(self, student, title, total, start, **extra):
        return Enrollment.objects.create(student=student, title=title, total_count=total, start_date=start, **extra)

    def session(self, enrollment, day_offset, **extra):
        day = DAY + datetime.timedelta(days=day_offset)
        start = datetime.datetime(day.year, day.month, day.day, 15, tzinfo=TZ)
        return LessonSession.objects.create(
            enrollment=enrollment, start_at=start, end_at=start + datetime.timedelta(minutes=50), **extra
        )

    def results(self, path):
        response = self.get(path, self.raw)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["results"]

    def ids(self, path):
        return [e["id"] for e in self.results(path)]


class EnrollmentListTests(EnrollmentApiTestCase):
    def test_default_is_active_enrollments_of_my_students(self):
        # 수강생 이름순 → 시작일 최신순. 종료 레슨권·다른 강사의 레슨권은 빠지고, 보관 수강생의 레슨권은 나온다
        self.assertEqual(self.ids(LIST), [self.theory.pk, self.piano.pk, self.violin.pk])

    def test_counts_follow_session_rules(self):
        piano = next(e for e in self.results(LIST) if e["id"] == self.piano.pk)
        self.assertEqual(set(piano), FIELDS)
        self.assertEqual(
            {k: piano[k] for k in ("total_count", "used_count", "remaining_count", "overflow_count")}
            | {"scheduled_count": piano["scheduled_count"]},
            {"total_count": 8, "used_count": 3, "remaining_count": 5, "overflow_count": 0, "scheduled_count": 2},
        )
        self.assertEqual(piano["remaining_state"], "normal")
        self.assertEqual(piano["student"], {"id": self.minji.pk, "name": "김민지"})
        self.assertEqual((piano["status"], piano["status_display"]), ("active", "진행 중"))
        self.assertEqual(piano["start_date"], "2026-12-01")

    def test_exhausted_low_and_overflow(self):
        by_id = {e["id"]: e for e in self.results(LIST + "?status=all")}
        theory = by_id[self.theory.pk]
        self.assertEqual((theory["remaining_count"], theory["remaining_state"]), (0, "exhausted"))
        self.assertGreater(theory["scheduled_count"], theory["remaining_count"])  # 잔여를 넘는 일정
        self.assertEqual(by_id[self.violin.pk]["remaining_state"], "low")
        old = by_id[self.old.pk]
        self.assertEqual(
            (old["used_count"], old["remaining_count"], old["overflow_count"], old["remaining_state"]),
            (5, 0, 1, "exhausted"),
        )
        self.assertEqual((old["status"], old["status_display"]), ("ended", "종료"))

    def test_matches_web_calculation(self):
        # 웹 화면이 쓰는 with_usage()·잔여 초과 경고 계산과 숫자가 같다
        for e in Enrollment.objects.with_usage().filter(student__teacher=self.teacher):
            body = self.get(detail(e.pk), self.raw).json()
            scheduled, remaining = scheduled_over_remaining(e)
            self.assertEqual(body["used_count"], e.used_count)
            self.assertEqual(body["remaining_count"], max(remaining, 0))
            self.assertEqual(body["overflow_count"], e.overflow_count)
            self.assertEqual(body["scheduled_count"], scheduled)
            self.assertEqual(body["remaining_state"], e.remaining_state or "normal")

    def test_status_filter(self):
        self.assertEqual(self.ids(LIST + "?status=ended"), [self.old.pk])
        self.assertEqual(self.ids(LIST + "?status=all"), [self.theory.pk, self.piano.pk, self.old.pk, self.violin.pk])

    def test_student_filter_includes_archived_student(self):
        self.assertEqual(self.ids(LIST + f"?student={self.minji.pk}"), [self.theory.pk, self.piano.pk])
        self.assertEqual(self.ids(LIST + f"?student={self.dahye.pk}"), [self.violin.pk])

    def test_student_without_enrollment_is_empty(self):
        empty = Student.objects.create(teacher=self.teacher, name="최신규")
        self.assertEqual(self.ids(LIST + f"?student={empty.pk}"), [])

    def test_other_teachers_student_looks_like_missing(self):
        other = self.assertError(self.get(LIST + f"?student={self.other_student.pk}", self.raw), 404, "not_found")
        missing = self.assertError(self.get(LIST + "?student=999999", self.raw), 404, "not_found")
        self.assertEqual(other["message"], missing["message"])

    def test_invalid_conditions_reported_together(self):
        body = self.assertError(
            self.get(LIST + "?status=done&student=abc&page_size=0", self.raw), 400, "validation_error"
        )
        self.assertEqual({f["field"] for f in body["fields"]}, {"status", "student", "page_size"})

    def test_student_must_be_plain_digits(self):
        for bad in ["-1", "0", "+3", " 3", "3.0", "١"]:
            with self.subTest(bad=bad):
                self.assertError(self.get(LIST + f"?student={bad}", self.raw), 400, "validation_error")

    def test_pagination(self):
        response = self.get(LIST + "?status=all&page_size=3", self.raw).json()
        self.assertEqual(response["count"], 4)
        self.assertEqual(len(response["results"]), 3)
        self.assertIn("page=2", response["next"])
        self.assertError(self.get(LIST + "?page=3", self.raw), 404, "not_found")

    def test_memo_is_not_exposed(self):
        self.piano.memo = "어머니 연락 010-0000-0000"
        self.piano.save()
        self.assertNotIn("010-0000-0000", self.get(LIST, self.raw).content.decode())
        self.assertNotIn("010-0000-0000", self.get(detail(self.piano.pk), self.raw).content.decode())
        self.assertNotIn("병원 진료", self.get(LIST, self.raw).content.decode())

    def test_query_count_does_not_grow_with_rows(self):
        path = LIST + "?status=all&page_size=100"
        self.get(path, self.raw)  # 첫 호출은 키 마지막 사용 시각 기록이 더해지므로 제외
        with CaptureQueriesContext(connection) as before:
            self.assertEqual(len(self.results(path)), 4)
        for i in range(5):
            extra = self.enrollment(self.minji, f"추가 {i}", 4, DAY)
            self.session(extra, 30 + i, status="completed")
            self.session(extra, 40 + i)
        with CaptureQueriesContext(connection) as after:
            self.assertEqual(len(self.results(path)), 9)
        self.assertEqual(len(after), len(before))


class EnrollmentDetailTests(EnrollmentApiTestCase):
    def test_detail_includes_ended(self):
        body = self.get(detail(self.old.pk), self.raw).json()
        self.assertEqual(set(body), FIELDS)
        self.assertEqual((body["id"], body["title"], body["status"]), (self.old.pk, "피아노 4회", "ended"))

    def test_other_teachers_enrollment_looks_like_missing(self):
        other = self.assertError(self.get(detail(self.others.pk), self.raw), 404, "not_found")
        missing = self.assertError(self.get(detail(999999), self.raw), 404, "not_found")
        self.assertEqual(other["message"], missing["message"])
        self.assertNotIn("첼로", str(other))
        self.assertNotIn("타인 메모", str(other))


class EnrollmentAccessTests(EnrollmentApiTestCase):
    def test_needs_read_scope(self):
        raw, _ = make_key(self.teacher, [scopes.SESSIONS_WRITE])
        self.assertError(self.get(LIST, raw), 403, "insufficient_scope")
        self.assertError(self.get(detail(self.piano.pk), raw), 403, "insufficient_scope")

    def test_needs_api_key(self):
        self.assertError(self.get(LIST), 401, "not_authenticated")
        self.assertError(self.get(detail(self.piano.pk)), 401, "not_authenticated")

    def test_read_only(self):
        for method in ("post", "put", "patch", "delete"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(detail(self.piano.pk), HTTP_AUTHORIZATION=f"Bearer {self.raw}")
                self.assertEqual(response.status_code, 405, response.content)
