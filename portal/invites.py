"""수강생 초대·연결 규칙 (#84). 화면(뷰)은 이 함수만 부르고, 거부 사유는 InviteError 문장으로 보여 준다.

동시 요청 규칙: 기존 수강생 행이 필요하면 먼저 잠근다. 계정을 잠그는 작업은 그다음 계정 행을 PK 순으로
잠그고, 마지막에 초대 행을 잠근다. 승인으로 같은 계정의 다른 초대를 취소하므로 초대 행을 잠근 채 계정 행을
기다리지 않는다. 연결은 Student.account(OneToOne, DB UNIQUE)에만 저장한다.
"""

import datetime

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from lessons.services import lock_student
from portal.models import INVITE_TTL_MINUTES, StudentInvite
from students.models import Student


class InviteError(Exception):
    """화면에 그대로 보여 줄 거부 사유."""


def registration_queue(teacher):
    """강사가 다시 열 수 있는 QR과 아직 처리하지 않은 요청."""
    return StudentInvite.objects.filter(registration_teacher=teacher).filter(
        Q(status=StudentInvite.Status.ISSUED, expires_at__gte=timezone.now())
        | Q(status=StudentInvite.Status.REQUESTED, requested_by__isnull=False)
    )


def account_refusal(user, *, teacher_id):
    """이 계정을 수강생 계정으로 연결할 수 없는 이유. 연결할 수 있으면 None."""
    if user.is_staff or user.is_superuser:
        return "관리자 계정은 수강생 계정으로 연결할 수 없습니다."
    if user.pk == teacher_id or user.students.exists() or registration_queue(user).exists():
        return "수강생을 관리하는 강사 계정은 수강생 계정으로 연결할 수 없습니다. 다른 계정으로 로그인하세요."
    if Student.objects.filter(account=user).exists():
        return "이 계정은 이미 다른 수강생 기록에 연결돼 있습니다."
    return None


def _close_pending(student, *, keep=None):
    """수강생의 대기 중 초대(발급·요청)를 취소로. keep은 남길 초대."""
    qs = StudentInvite.objects.filter(
        student=student, status__in=[StudentInvite.Status.ISSUED, StudentInvite.Status.REQUESTED]
    )
    if keep is not None:
        qs = qs.exclude(pk=keep.pk)
    return _cancel_invites(qs)


def _cancel_invites(qs):
    return qs.update(status=StudentInvite.Status.CANCELLED, decided_at=timezone.now())


def issue(student):
    """새 일회용 초대를 발급한다. 이전 대기 초대는 취소된다(재발급). 이미 연결된 기록이나 보관된 기록은 거부."""
    with transaction.atomic():
        locked = lock_student(student.pk)
        if not locked.is_active:
            raise InviteError("보관된 수강생에게는 초대를 만들 수 없습니다. 보관을 해제한 뒤 다시 시도하세요.")
        if locked.account_id:
            raise InviteError("이미 수강생 계정이 연결돼 있습니다. 다른 계정으로 바꾸려면 먼저 연결을 해제하세요.")
        _close_pending(locked)
        return _new_invite(student=locked)


def _new_invite(**target):
    expires = timezone.now() + datetime.timedelta(minutes=INVITE_TTL_MINUTES)
    return StudentInvite.objects.create(expires_at=expires, **target)


def issue_registration(teacher):
    """수강생 기록을 만들지 않고 등록용 QR을 발급한다."""
    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=teacher.pk)
        if Student.objects.filter(account=teacher).exists():
            raise InviteError("수강생 계정은 등록 초대를 만들 수 없습니다.")
        _cancel_invites(StudentInvite.objects.filter(registration_teacher=teacher, status=StudentInvite.Status.ISSUED))
        return _new_invite(registration_teacher=teacher)


def request_link(token, user):
    """수강생 계정이 초대(QR)로 연결을 요청한다. 같은 계정이 다시 요청하면 그대로 둔다."""
    with transaction.atomic():
        # 기존 기록용 초대는 승인·보관과 같은 순서로 수강생 행을 먼저 잠근다.
        student = Student.objects.select_for_update(of=("self",)).filter(invites__token=token).first()
        # 승인과 같은 계정 잠금을 써서 승인 직후 새 대기 요청이 남지 않게 한다.
        account = get_user_model().objects.select_for_update().get(pk=user.pk)
        invite = StudentInvite.objects.select_for_update().filter(token=token).first()
        if invite is None:
            raise InviteError("올바르지 않은 초대입니다. 강사에게 QR을 다시 받아 주세요.")
        if invite.status == StudentInvite.Status.REQUESTED and invite.requested_by_id == user.pk:
            return invite
        if not invite.is_open:
            raise InviteError("만료됐거나 이미 사용된 초대입니다. 강사에게 새 QR을 받아 주세요.")
        if student is not None and (not student.is_active or student.account_id):
            raise InviteError("이 초대로는 더 이상 연결할 수 없습니다. 강사에게 새 QR을 받아 주세요.")
        teacher_id = invite.registration_teacher_id or student.teacher_id
        refusal = account_refusal(account, teacher_id=teacher_id)
        if refusal:
            raise InviteError(refusal)
        invite.status = StudentInvite.Status.REQUESTED
        invite.requested_by = user
        invite.requested_at = timezone.now()
        invite.save(update_fields=["status", "requested_by", "requested_at"])
        return invite


def approve(invite):
    """강사가 요청 계정을 확인하고 승인한다. 수강생 기록에 계정을 연결하고 다른 대기 초대는 취소."""
    with transaction.atomic():
        student = lock_student(invite.student_id)
        account = _lock_approval_accounts(student.teacher_id, invite.requested_by_id)
        current = StudentInvite.objects.select_for_update().get(pk=invite.pk)
        if current.status != StudentInvite.Status.REQUESTED or account is None or current.requested_by_id != account.pk:
            raise InviteError("승인할 요청이 없습니다. 화면을 다시 확인하세요.")
        # 요청 뒤에 보관된 기록에는 새 계정을 연결하지 않는다 (PR #94 리뷰 P2: 보관 기록의 과거 수업·대화 노출 방지)
        if not student.is_active:
            raise InviteError(
                "보관된 수강생에게는 계정을 연결할 수 없습니다. 보관을 해제한 뒤 새 QR로 다시 연결하세요."
            )
        if student.account_id:
            raise InviteError("이미 수강생 계정이 연결돼 있습니다.")
        _check_approval_accounts(account, teacher_id=student.teacher_id)
        student.account = account
        try:
            with transaction.atomic():  # 혹시 남은 경합도 DB UNIQUE 충돌을 500이 아닌 연결 오류로
                student.save(update_fields=["account", "updated_at"])
        except IntegrityError:
            raise InviteError("이 계정은 이미 다른 수강생 기록에 연결돼 있습니다.") from None
        _mark_approved(current)
        _close_pending(student, keep=current)
        return current


def _lock_approval_accounts(teacher_id, account_id):
    accounts = get_user_model().objects.select_for_update().filter(pk__in=(teacher_id, account_id)).order_by("pk")
    return {account.pk: account for account in accounts}.get(account_id)


def _check_approval_accounts(account, *, teacher_id):
    if Student.objects.filter(account_id=teacher_id).exists():
        raise InviteError("수강생 계정은 등록·연결 요청을 승인할 수 없습니다.")
    refusal = account_refusal(account, teacher_id=teacher_id)
    if refusal:
        raise InviteError(refusal)


def _mark_approved(invite, *fields):
    invite.status = StudentInvite.Status.APPROVED
    invite.decided_at = timezone.now()
    invite.save(update_fields=["status", "decided_at", *fields])
    _cancel_invites(
        StudentInvite.objects.filter(
            requested_by_id=invite.requested_by_id,
            status=StudentInvite.Status.REQUESTED,
        ).exclude(pk=invite.pk)
    )


def approve_registration(invite, student):
    """검증된 폼의 수강생 정보를 요청 계정과 함께 저장하고 초대를 닫는다."""
    with transaction.atomic():
        account = _lock_approval_accounts(invite.registration_teacher_id, invite.requested_by_id)
        current = StudentInvite.objects.select_for_update().get(pk=invite.pk)
        if current.status == StudentInvite.Status.APPROVED and current.registration_teacher_id and current.student_id:
            return current.student
        if (
            current.status != StudentInvite.Status.REQUESTED
            or account is None
            or current.requested_by_id != account.pk
            or not current.registration_teacher_id
            or current.student_id
        ):
            raise InviteError("등록할 요청이 없습니다. 화면을 다시 확인하세요.")
        student.teacher_id = current.registration_teacher_id
        _check_approval_accounts(account, teacher_id=student.teacher_id)
        student.account = account
        try:
            with transaction.atomic():
                student.save()
        except IntegrityError:
            if Student.objects.filter(account=student.account).exists():
                raise InviteError("이 계정은 이미 다른 수강생 기록에 연결돼 있습니다.") from None
            raise
        current.student = student
        _mark_approved(current, "student")
        return student


def cancel(invite):
    """강사가 대기 중 초대를 취소하거나 요청을 거절한다. 이미 승인·취소된 초대는 그대로."""
    with transaction.atomic():
        current = StudentInvite.objects.select_for_update().get(pk=invite.pk)
        if current.status in (StudentInvite.Status.ISSUED, StudentInvite.Status.REQUESTED):
            current.status = StudentInvite.Status.CANCELLED
            current.decided_at = timezone.now()
            current.save(update_fields=["status", "decided_at"])
        return current


def unlink(student):
    """잘못 연결한 경우 강사가 연결을 해제한다. 해제된 계정은 바로 수강생 화면에 접근할 수 없다."""
    with transaction.atomic():
        locked = lock_student(student.pk)
        if not locked.account_id:
            raise InviteError("연결된 수강생 계정이 없습니다.")
        locked.account = None
        locked.save(update_fields=["account", "updated_at"])
        _close_pending(locked)
        return locked
