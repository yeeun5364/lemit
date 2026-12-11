"""#84 일회용 QR로 수강생 초대·연결: 발급·재발급·취소, 스캔 → 로그인/가입 → 연결 요청, 강사 승인·거절, 연결 해제."""

import datetime
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from portal import invites
from portal.models import StudentInvite
from students.models import Student

User = get_user_model()
PASSWORD = "Lemit-pass-9876"


class InviteTestCase(TestCase):
    def setUp(self):
        self.teacher = User.objects.create_user(email="teacher@example.com", password=PASSWORD, name="박강사")
        self.other_teacher = User.objects.create_user(email="other@example.com", password=PASSWORD, name="최강사")
        self.student = Student.objects.create(teacher=self.teacher, name="김하늘")
        Student.objects.create(teacher=self.other_teacher, name="최강사의 학생")
        self.account = User.objects.create_user(email="haneul@example.com", password=PASSWORD, name="김하늘")
        self.detail = reverse("students:detail", args=[self.student.pk])

    def issue(self):
        self.client.force_login(self.teacher)
        self.client.post(reverse("students:invite_issue", args=[self.student.pk]))
        return StudentInvite.objects.filter(student=self.student).latest("id")

    def join_url(self, invite):
        return reverse("portal:join", args=[invite.token])

    def request_as(self, user, invite):
        self.client.force_login(user)
        return self.client.post(self.join_url(invite), follow=True)

    def approve(self, invite):
        self.client.force_login(self.teacher)
        url = reverse("students:invite_approve", args=[self.student.pk, invite.pk])
        return self.client.post(url, follow=True)


class IssueTests(InviteTestCase):
    def test_teacher_issues_short_lived_qr_shown_on_student_detail(self):
        invite = self.issue()
        self.assertEqual(invite.status, StudentInvite.Status.ISSUED)
        left = invite.expires_at - timezone.now()
        self.assertTrue(datetime.timedelta(minutes=9) < left <= datetime.timedelta(minutes=10))
        html = self.client.get(self.detail).content.decode()
        self.assertIn("<svg", html)
        self.assertIn(self.join_url(invite), html)
        self.assertIn("스캔 대기", html)

    def test_reissue_cancels_previous_invite(self):
        first = self.issue()
        second = self.issue()
        first.refresh_from_db()
        self.assertEqual(first.status, StudentInvite.Status.CANCELLED)
        self.assertEqual(second.status, StudentInvite.Status.ISSUED)

    def test_cannot_issue_for_linked_or_archived_student(self):
        Student.objects.filter(pk=self.student.pk).update(account=self.account)
        self.client.force_login(self.teacher)
        r = self.client.post(reverse("students:invite_issue", args=[self.student.pk]), follow=True)
        self.assertContains(r, "이미 수강생 계정이 연결돼 있습니다")
        Student.objects.filter(pk=self.student.pk).update(account=None, is_active=False)
        r = self.client.post(reverse("students:invite_issue", args=[self.student.pk]), follow=True)
        self.assertContains(r, "보관된 수강생에게는 초대를 만들 수 없습니다")
        self.assertFalse(StudentInvite.objects.exists())

    def test_teacher_can_cancel_open_invite(self):
        invite = self.issue()
        self.client.post(reverse("students:invite_cancel", args=[self.student.pk, invite.pk]))
        invite.refresh_from_db()
        self.assertEqual(invite.status, StudentInvite.Status.CANCELLED)
        self.client.force_login(self.account)
        self.assertContains(self.client.get(self.join_url(invite)), "만료됐거나 이미 사용된 초대입니다")


class JoinFlowTests(InviteTestCase):
    def test_anonymous_scan_offers_login_and_signup_that_come_back(self):
        invite = self.issue()
        self.client.logout()
        r = self.client.get(self.join_url(invite))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "박강사")
        self.assertContains(r, f"{reverse('login')}?next=/me/join/")
        self.assertContains(r, f"{reverse('signup')}?next=/me/join/")
        r = self.client.post(self.join_url(invite))
        self.assertRedirects(r, f"{reverse('login')}?next={self.join_url(invite)}", fetch_redirect_response=False)
        self.assertEqual(StudentInvite.objects.get().status, StudentInvite.Status.ISSUED)

    def test_new_signup_returns_to_invite_and_requests(self):
        invite = self.issue()
        self.client.logout()
        data = {"email": "new@example.com", "name": "새 수강생", "password1": PASSWORD, "password2": PASSWORD}
        r = self.client.post(
            f"{reverse('signup')}?next={self.join_url(invite)}", {**data, "next": self.join_url(invite)}
        )
        self.assertRedirects(r, self.join_url(invite))
        self.client.post(self.join_url(invite))
        invite.refresh_from_db()
        self.assertEqual(
            (invite.status, invite.requested_by.email), (StudentInvite.Status.REQUESTED, "new@example.com")
        )

    def test_signup_page_guides_teacher_and_student(self):
        """#100: 일반 회원가입 화면은 강사 가입과 수강생 QR 초대 경로를 구분해 안내한다."""
        self.client.logout()
        r = self.client.get(reverse("signup"))
        self.assertContains(r, "강사·수강생 계정 만들기")
        self.assertContains(r, 'id="guide-teacher"')
        self.assertContains(r, 'id="guide-student"')
        self.assertContains(r, "초대 QR")
        for step in ("초대 QR 스캔", "가입 또는 로그인", "'연결 요청'", "강사가 승인하면"):
            self.assertContains(r, step)
        self.assertNotContains(r, "수강생 계정을 만들어요")
        self.assertContains(r, f'href="{reverse("login")}"')

    def test_signup_from_invite_shows_student_guide_and_login_keeps_next(self):
        """#100: QR에서 온 가입 화면은 수강생 안내만, '로그인' 링크도 초대 화면으로 돌아오게 한다."""
        invite = self.issue()
        self.client.logout()
        r = self.client.get(f"{reverse('signup')}?next={self.join_url(invite)}")
        self.assertContains(r, "수강생 계정 만들기")
        self.assertContains(r, "수강생 계정을 만들어요")
        self.assertNotContains(r, 'id="guide-teacher"')
        self.assertContains(r, f'href="{reverse("login")}?next={self.join_url(invite)}"')

    def test_outside_next_shows_no_invite_guide(self):
        self.client.logout()
        for url in (reverse("signup"), reverse("login")):
            r = self.client.get(f"{url}?next=https://evil.example.com/me/join/x/")
            self.assertNotContains(r, "수강생 계정을 만들어요", msg_prefix=url)
            self.assertNotContains(r, "수강생 계정 연결: 로그인하면", msg_prefix=url)
            self.assertNotContains(r, "evil.example.com", msg_prefix=url)

    def test_existing_account_login_returns_to_invite_and_requests(self):
        """#100: 기존 계정은 QR → 로그인 → 같은 초대 화면으로 돌아와 연결 요청한다."""
        invite = self.issue()
        self.client.logout()
        login_url = f"{reverse('login')}?next={self.join_url(invite)}"
        r = self.client.get(login_url)
        self.assertContains(r, "수강생 계정 연결: 로그인하면 초대 화면으로 돌아가요")
        self.assertContains(r, f'href="{reverse("signup")}?next={self.join_url(invite)}"')
        r = self.client.post(
            login_url, {"username": "haneul@example.com", "password": PASSWORD, "next": self.join_url(invite)}
        )
        self.assertRedirects(r, self.join_url(invite))
        self.client.post(self.join_url(invite))
        invite.refresh_from_db()
        self.assertEqual((invite.status, invite.requested_by), (StudentInvite.Status.REQUESTED, self.account))

    def test_signup_ignores_outside_next(self):
        data = {"email": "x@example.com", "name": "x", "password1": PASSWORD, "password2": PASSWORD}
        r = self.client.post(reverse("signup"), {**data, "next": "https://evil.example.com/"})
        self.assertRedirects(r, reverse("home"), fetch_redirect_response=False)

    def test_request_then_approve_gives_access_only_after_approval(self):
        invite = self.issue()
        r = self.request_as(self.account, invite)
        self.assertContains(r, "연결을 요청했어요")
        self.assertEqual(self.client.get(reverse("portal:lessons")).status_code, 404)  # 승인 전에는 수강 기록 없음
        self.client.force_login(self.teacher)
        html = self.client.get(self.detail).content.decode()
        self.assertIn("haneul@example.com", html)
        self.assertIn("승인 대기", html)
        r = self.approve(invite)
        self.assertContains(r, "haneul@example.com 계정을")
        self.student.refresh_from_db()
        self.assertEqual(self.student.account, self.account)
        invite.refresh_from_db()
        self.assertEqual(invite.status, StudentInvite.Status.APPROVED)
        self.client.force_login(self.account)
        self.assertEqual(self.client.get(reverse("portal:lessons")).status_code, 200)
        self.assertRedirects(self.client.get(self.join_url(invite)), reverse("portal:lessons"))

    def test_teacher_rejects_request(self):
        invite = self.issue()
        self.request_as(self.account, invite)
        self.client.force_login(self.teacher)
        self.client.post(reverse("students:invite_cancel", args=[self.student.pk, invite.pk]))
        invite.refresh_from_db()
        self.assertEqual(invite.status, StudentInvite.Status.CANCELLED)
        self.assertIsNone(Student.objects.get(pk=self.student.pk).account)
        self.assertContains(self.approve(invite), "승인할 요청이 없습니다")


class RefusalTests(InviteTestCase):
    def test_expired_invite_is_refused(self):
        invite = self.issue()
        StudentInvite.objects.filter(pk=invite.pk).update(expires_at=timezone.now() - datetime.timedelta(seconds=1))
        r = self.request_as(self.account, invite)
        self.assertContains(r, "만료됐거나 이미 사용된 초대입니다")
        self.assertEqual(StudentInvite.objects.get().status, StudentInvite.Status.ISSUED)

    def test_used_invite_cannot_be_reused_by_another_account(self):
        invite = self.issue()
        self.request_as(self.account, invite)
        self.approve(invite)
        other = User.objects.create_user(email="other.student@example.com", password=PASSWORD, name="다른 학생")
        self.assertContains(self.request_as(other, invite), "만료됐거나 이미 사용된 초대입니다")
        self.assertEqual(Student.objects.get(pk=self.student.pk).account, self.account)

    def test_second_requester_cannot_take_over_pending_request(self):
        invite = self.issue()
        self.request_as(self.account, invite)
        other = User.objects.create_user(email="other.student@example.com", password=PASSWORD, name="다른 학생")
        self.assertContains(self.request_as(other, invite), "만료됐거나 이미 사용된 초대입니다")
        self.assertEqual(StudentInvite.objects.get().requested_by, self.account)

    def test_teacher_admin_or_already_linked_accounts_are_refused(self):
        admin = User.objects.create_superuser(email="admin@example.com", password=PASSWORD, name="관리자")
        linked = User.objects.create_user(email="linked@example.com", password=PASSWORD, name="이미 연결")
        Student.objects.create(teacher=self.teacher, name="다른 수강생", account=linked)
        invite = self.issue()
        for user, reason in (
            (self.other_teacher, "강사 계정은 수강생 계정으로 연결할 수 없습니다"),
            (admin, "관리자 계정은"),
            (linked, "이미 다른 수강생 기록에 연결돼 있습니다"),
        ):
            self.assertContains(self.request_as(user, invite), reason, msg_prefix=user.email)
        self.assertEqual(StudentInvite.objects.get().status, StudentInvite.Status.ISSUED)

    def test_double_approve_links_once(self):
        invite = self.issue()
        self.request_as(self.account, invite)
        self.approve(invite)
        r = self.approve(invite)
        self.assertContains(r, "승인할 요청이 없습니다")
        self.assertEqual(Student.objects.filter(account=self.account).count(), 1)

    def test_unknown_token_is_404(self):
        self.client.force_login(self.account)
        self.assertEqual(self.client.get(reverse("portal:join", args=["nope"])).status_code, 404)


class PermissionTests(InviteTestCase):
    def test_other_teacher_cannot_touch_invites(self):
        invite = self.issue()
        self.request_as(self.account, invite)
        self.client.force_login(self.other_teacher)
        urls = (
            reverse("students:invite_issue", args=[self.student.pk]),
            reverse("students:invite_approve", args=[self.student.pk, invite.pk]),
            reverse("students:invite_cancel", args=[self.student.pk, invite.pk]),
            reverse("students:unlink", args=[self.student.pk]),
        )
        for url in urls:
            self.assertEqual(self.client.post(url).status_code, 404, url)
        invite.refresh_from_db()
        self.assertEqual(invite.status, StudentInvite.Status.REQUESTED)
        self.assertIsNone(Student.objects.get(pk=self.student.pk).account)

    def test_student_account_cannot_approve_itself(self):
        invite = self.issue()
        self.request_as(self.account, invite)
        Student.objects.filter(pk=self.student.pk).update(account=None)
        peer = Student.objects.create(teacher=self.teacher, name="연결된 학생")
        linked = User.objects.create_user(email="s2@example.com", password=PASSWORD, name="학생2")
        Student.objects.filter(pk=peer.pk).update(account=linked)
        self.client.force_login(linked)  # 수강생 계정: 강사 화면 POST는 403
        url = reverse("students:invite_approve", args=[self.student.pk, invite.pk])
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertIsNone(Student.objects.get(pk=self.student.pk).account)

    def test_unlink_blocks_access_immediately(self):
        invite = self.issue()
        self.request_as(self.account, invite)
        self.approve(invite)
        self.client.force_login(self.teacher)
        r = self.client.post(reverse("students:unlink", args=[self.student.pk]), follow=True)
        self.assertContains(r, "수강생 계정 연결을 해제했습니다")
        self.assertIsNone(Student.objects.get(pk=self.student.pk).account)
        self.client.force_login(self.account)
        self.assertEqual(self.client.get(reverse("portal:lessons")).status_code, 404)
        self.assertEqual(self.client.get(reverse("portal:messages")).status_code, 404)


class ApproveRaceTests(InviteTestCase):
    """PR #94 리뷰 P2: 요청 뒤 보관, 같은 계정의 동시 승인."""

    def test_archived_after_request_cannot_be_approved(self):
        invite = self.issue()
        self.request_as(self.account, invite)
        Student.objects.filter(pk=self.student.pk).update(is_active=False)  # 요청을 받은 뒤 보관
        r = self.approve(invite)
        self.assertContains(r, "보관된 수강생에게는 계정을 연결할 수 없습니다")
        self.assertIsNone(Student.objects.get(pk=self.student.pk).account)
        self.assertEqual(StudentInvite.objects.get(pk=invite.pk).status, StudentInvite.Status.REQUESTED)

    def test_same_account_requested_for_two_students_links_once(self):
        other = Student.objects.create(teacher=self.teacher, name="두 번째 기록")
        first = self.issue()
        self.request_as(self.account, first)
        self.client.force_login(self.teacher)
        self.client.post(reverse("students:invite_issue", args=[other.pk]))
        second = StudentInvite.objects.filter(student=other).latest("id")
        self.request_as(self.account, second)
        self.approve(first)
        self.client.force_login(self.teacher)
        r = self.client.post(reverse("students:invite_approve", args=[other.pk, second.pk]), follow=True)
        self.assertContains(r, "승인할 요청이 없습니다")
        second.refresh_from_db()
        self.assertEqual(second.status, StudentInvite.Status.CANCELLED)
        self.assertEqual(Student.objects.filter(account=self.account).count(), 1)

    def test_unique_conflict_becomes_link_error_not_500(self):
        """잠금 확인을 지나친 경합을 흉내: 미연결 확인이 통과해도 DB UNIQUE 충돌은 연결 오류로 바뀐다."""
        from unittest import mock

        Student.objects.create(teacher=self.teacher, name="이미 연결된 기록", account=self.account)
        invite = self.issue()
        StudentInvite.objects.filter(pk=invite.pk).update(
            status=StudentInvite.Status.REQUESTED, requested_by=self.account, requested_at=timezone.now()
        )
        with mock.patch("portal.invites.account_refusal", return_value=None):
            r = self.approve(invite)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "이미 다른 수강생 기록에 연결돼 있습니다")
        self.assertIsNone(Student.objects.get(pk=self.student.pk).account)
        self.assertEqual(Student.objects.filter(account=self.account).count(), 1)


class RegistrationInviteTests(InviteTestCase):
    def issue_registration(self):
        self.client.force_login(self.teacher)
        response = self.client.post(reverse("students:registration_issue"))
        invite = StudentInvite.objects.get(registration_teacher=self.teacher)
        url = reverse("students:registration_invite", args=[invite.pk])
        self.assertRedirects(response, url)
        return invite, url

    def test_new_signup_can_request_and_teacher_registers_then_student_can_access(self):
        initial_count = Student.objects.count()
        invite, url = self.issue_registration()
        page = self.client.get(url)
        self.assertContains(page, "<svg")
        self.assertContains(page, self.join_url(invite))
        self.assertIsNone(invite.student_id)
        self.assertEqual(Student.objects.count(), initial_count)

        self.client.logout()
        self.assertContains(self.client.get(self.join_url(invite)), "박강사")
        response = self.client.post(
            reverse("signup"),
            {
                "email": "new-qr@example.com",
                "name": "새 수강생",
                "password1": PASSWORD,
                "password2": PASSWORD,
                "next": self.join_url(invite),
            },
        )
        self.assertRedirects(response, self.join_url(invite))
        self.assertContains(self.client.post(self.join_url(invite), follow=True), "연결을 요청했어요")
        self.assertEqual(self.client.get(reverse("portal:lessons")).status_code, 404)
        self.assertEqual(Student.objects.count(), initial_count)

        self.client.force_login(self.teacher)
        queue = self.client.get(reverse("students:create"))
        self.assertContains(queue, url)
        form_page = self.client.get(url)
        self.assertContains(form_page, "new-qr@example.com")
        self.assertEqual(form_page.context["form"].initial["name"], "새 수강생")
        response = self.client.post(url, {"name": "새 수강생", "phone": "010-1234-5678"})
        invite.refresh_from_db()
        student = invite.student
        self.assertEqual(invite.status, StudentInvite.Status.APPROVED)
        self.assertEqual((student.teacher, student.account), (self.teacher, invite.requested_by))
        self.assertEqual(student.phone, "010-1234-5678")
        destination = reverse("students:detail", args=[student.pk])
        self.assertRedirects(response, destination)
        self.assertRedirects(self.client.post(url, {"name": "중복 요청"}), destination)
        self.assertEqual(Student.objects.count(), initial_count + 1)

        self.client.force_login(invite.requested_by)
        self.assertRedirects(self.client.get(self.join_url(invite)), reverse("portal:lessons"))

    def test_only_issuing_teacher_can_see_request_or_register_or_cancel(self):
        invite, url = self.issue_registration()
        self.request_as(self.account, invite)
        cancel = reverse("students:registration_cancel", args=[invite.pk])
        self.client.force_login(self.other_teacher)
        self.assertNotContains(self.client.get(reverse("students:create")), self.account.email)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {"name": self.account.name}).status_code, 404)
        self.assertEqual(self.client.post(cancel).status_code, 404)
        invite.refresh_from_db()
        self.assertEqual(invite.status, StudentInvite.Status.REQUESTED)
        self.assertIsNone(invite.student_id)

    def test_invalid_registration_can_be_retried_or_cancelled(self):
        invite, url = self.issue_registration()
        self.request_as(self.account, invite)
        self.client.force_login(self.teacher)
        response = self.client.post(url, {"name": self.account.name, "is_minor": "on"})
        self.assertFormError(response.context["form"], "guardian_phone", "미성년자는 보호자 연락처가 필요합니다.")
        invite.refresh_from_db()
        self.assertEqual(invite.status, StudentInvite.Status.REQUESTED)
        self.assertIsNone(invite.student_id)

        cancel = reverse("students:registration_cancel", args=[invite.pk])
        self.assertRedirects(self.client.post(cancel), reverse("students:create"))
        self.client.post(url, {"name": self.account.name})
        invite.refresh_from_db()
        self.assertEqual(invite.status, StudentInvite.Status.CANCELLED)
        self.assertIsNone(invite.student_id)

    def test_already_linked_account_is_refused_at_registration(self):
        invite, url = self.issue_registration()
        self.request_as(self.account, invite)
        Student.objects.filter(pk=self.student.pk).update(account=self.account)
        self.client.force_login(self.teacher)
        response = self.client.post(url, {"name": self.account.name})
        self.assertContains(response, "이미 다른 수강생 기록에 연결돼 있습니다")
        invite.refresh_from_db()
        self.assertIsNone(invite.student_id)
        self.assertEqual(Student.objects.get(account=self.account), self.student)

    def test_registration_issuer_cannot_use_own_qr_before_adding_students(self):
        self.teacher.students.all().delete()
        invite, _ = self.issue_registration()
        response = self.client.post(self.join_url(invite), follow=True)
        self.assertContains(response, "강사 계정은 수강생 계정으로 연결할 수 없습니다")
        invite.refresh_from_db()
        self.assertEqual(invite.status, StudentInvite.Status.ISSUED)

    def test_reissue_closes_unscanned_qr_and_preserves_requested_invite(self):
        requested, _ = self.issue_registration()
        self.request_as(self.account, requested)
        self.client.force_login(self.teacher)
        url = reverse("students:registration_issue")
        self.client.post(url)
        previous = StudentInvite.objects.filter(registration_teacher=self.teacher).latest("id")
        self.client.post(url)
        newest = StudentInvite.objects.filter(registration_teacher=self.teacher).latest("id")
        previous.refresh_from_db()
        requested.refresh_from_db()
        self.assertEqual(previous.status, StudentInvite.Status.CANCELLED)
        self.assertEqual(requested.status, StudentInvite.Status.REQUESTED)
        self.assertTrue(newest.is_open)

    def test_registration_approval_closes_other_registration_and_existing_record_requests(self):
        current, url = self.issue_registration()
        other = invites.issue_registration(self.other_teacher)
        legacy = invites.issue(self.student)
        for invite in (current, other, legacy):
            self.request_as(self.account, invite)
        self.client.force_login(self.teacher)
        self.client.post(url, {"name": self.account.name})

        current.refresh_from_db()
        self.assertEqual(current.status, StudentInvite.Status.APPROVED)
        for invite in (other, legacy):
            invite.refresh_from_db()
            self.assertEqual(invite.status, StudentInvite.Status.CANCELLED)
        self.client.force_login(self.other_teacher)
        self.assertNotContains(self.client.get(reverse("students:create")), self.account.email)


class RegistrationConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.teacher = User.objects.create_user(email="teacher@example.com", name="QR 강사")
        self.other_teacher = User.objects.create_user(email="other@example.com", name="다른 강사")
        self.account = User.objects.create_user(email="student@example.com", name="수강생")
        self.invite = invites.issue_registration(self.teacher)
        self.invite = invites.request_link(self.invite.token, self.account)

    def test_registration_rechecks_teacher_after_waiting_for_account_lock(self):
        attempting_lock = Event()

        def observe_lock(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and "accounts_user" in sql:
                attempting_lock.set()
            return execute(sql, params, many, context)

        def register():
            try:
                with connection.execute_wrapper(observe_lock):
                    return invites.approve_registration(self.invite, Student(name=self.account.name))
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                User.objects.select_for_update().get(pk=self.teacher.pk)
                future = pool.submit(register)
                if not attempting_lock.wait(timeout=15):
                    future.result(timeout=1)
                    self.fail("등록 요청이 계정 잠금을 시도하지 않았습니다.")
                Student.objects.create(teacher=self.other_teacher, account=self.teacher, name=self.teacher.name)
            with self.assertRaisesMessage(invites.InviteError, "수강생 계정은 등록·연결 요청을 승인할 수 없습니다"):
                future.result(timeout=15)
        self.assertFalse(Student.objects.filter(teacher=self.teacher).exists())
        self.invite.refresh_from_db()
        self.assertEqual(self.invite.status, StudentInvite.Status.REQUESTED)

    def test_simultaneous_duplicate_registration_returns_same_student(self):
        start = Barrier(2)

        def register():
            try:
                start.wait(timeout=15)
                student = invites.approve_registration(self.invite, Student(name=self.account.name))
                return student.pk
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            submissions = [pool.submit(register) for _ in range(2)]
            first, second = (future.result(timeout=20) for future in submissions)
        self.assertEqual(first, second)
        self.assertEqual(Student.objects.filter(account=self.account).count(), 1)

    def test_legacy_and_registration_approval_cancel_loser_without_deadlocking(self):
        existing = Student.objects.create(teacher=self.other_teacher, name=self.account.name)
        legacy = invites.issue(existing)
        legacy = invites.request_link(legacy.token, self.account)
        start = Barrier(2)

        def approve(operation, *args):
            try:
                start.wait(timeout=15)
                operation(*args)
                return True
            except invites.InviteError:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(approve, invites.approve, legacy)
            second = pool.submit(approve, invites.approve_registration, self.invite, Student(name=self.account.name))
            self.assertNotEqual(first.result(timeout=20), second.result(timeout=20))
        self.invite.refresh_from_db()
        legacy.refresh_from_db()
        self.assertCountEqual(
            [self.invite.status, legacy.status],
            [StudentInvite.Status.APPROVED, StudentInvite.Status.CANCELLED],
        )
        self.assertEqual(Student.objects.filter(account=self.account).count(), 1)
