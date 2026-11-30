"""외부 API 뷰 (#102). 공통 규칙: 이슈 #102, 오류 코드: api.errors.

모든 API 뷰는 ApiView를 상속한다.
- 웹 화면의 '기본 로그인 필수'(LoginRequiredMiddleware)에서 빼고, 인증은 API 키로만 한다.
- 업무 규칙은 각 앱의 services·selectors를 호출한다 (웹과 같은 규칙).
- `required_scope`를 반드시 적는다 (api.permissions, 적지 않으면 거부).
- 데이터를 바꾸는 메서드(POST·PUT·PATCH·DELETE)의 처리 함수는 트랜잭션 하나로 감싼다 (#102 리뷰 P1).
  처리 중 예외가 나면(ApiError 포함) 그 요청의 변경은 모두 되돌아간다. 오류는 응답을 직접 만들지 말고 예외로 낸다.
  인증·권한·요청 제한(initial)은 이 트랜잭션 밖이라, 인증 실패·요청 횟수 기록은 오류 응답이어도 남는다.
"""

import datetime

from django.contrib.auth.decorators import login_not_required
from django.db import transaction
from django.db.models import Count, IntegerField, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from drf_spectacular.utils import OpenApiExample, extend_schema
from rest_framework import generics
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import SAFE_METHODS
from rest_framework.response import Response
from rest_framework.views import APIView

from api import scopes
from api.errors import ERRORS
from api.exceptions import ApiError
from api.pagination import ApiPagination, PageQuerySerializer
from api.schema import error_responses
from api.serializers import (
    SESSION_DEFAULT_DAYS,
    SESSION_MAX_DAYS,
    ClassifyRequestSerializer,
    ClassifyResponseSerializer,
    EnrollmentListQuerySerializer,
    EnrollmentSerializer,
    MeSerializer,
    SessionListQuerySerializer,
    SessionSerializer,
    StudentListQuerySerializer,
    StudentSerializer,
)
from inbox import classifier
from lessons.models import Enrollment, LessonSession
from students.models import Student


class ApiView(APIView):
    @classmethod
    def as_view(cls, **initkwargs):
        return login_not_required(super().as_view(**initkwargs))

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)  # 인증·권한·요청 제한
        name = request.method.lower()
        if request.method not in SAFE_METHODS and name in self.http_method_names and hasattr(self, name):
            # 이 요청의 view 객체에만 감싼 함수를 둔다 (클래스는 그대로)
            setattr(self, name, transaction.atomic(getattr(self, name)))


class MeView(ApiView):
    """연결 확인: 이 키의 주인과 범위·만료일을 돌려준다. 범위와 관계없이 유효한 키면 호출할 수 있다."""

    required_scope = scopes.ANY_VALID_KEY

    @extend_schema(
        summary="연결 확인 (키 정보)",
        description="API 키가 올바르게 설정됐는지 확인할 때 씁니다. 키 주인 이름과 범위·만료일을 돌려줍니다.",
        responses={200: MeSerializer, **error_responses()},
        tags=["연결 확인"],
    )
    def get(self, request):
        data = {"teacher": {"name": request.user.name}, "api_key": request.auth}
        return Response(MeSerializer(data).data)


@login_not_required
def error_docs(request):
    """오류 코드 설명 (공개). 오류 응답의 docs 링크가 이 화면의 #code로 연결된다."""
    return render(request, "api/error_docs.html", {"errors": sorted(ERRORS.items(), key=lambda kv: kv[1].status)})


class ClassifyView(ApiView):
    """메시지 분류 (#101). 웹 메시지함과 같은 모델·기준(inbox.classifier)을 쓰고, 아무것도 저장하지 않는다."""

    required_scope = scopes.READ

    @extend_schema(
        summary="메시지 분류",
        description=(
            "수강생 메시지 한 건을 휴강 요청·보강 요청·일정 변경·일반 메시지 중 하나로 분류합니다. "
            "결과는 참고용이며 메시지·회차·레슨권을 저장하거나 바꾸지 않습니다.\n\n"
            "- 필요 범위: `read`\n"
            "- 앞 500자만 분류합니다 (넘으면 `truncated: true`).\n"
            "- `is_low_confidence`가 true이거나 `scores`의 1·2위가 비슷하면 강사에게 확인하세요.\n"
            "- 모델을 쓸 수 없으면 `503 model_unavailable` (`retryable: true`)."
        ),
        request=ClassifyRequestSerializer,
        responses={
            200: ClassifyResponseSerializer,
            **error_responses("validation_error", "model_unavailable", write=True),
        },
        examples=[
            OpenApiExample(
                "일정 변경 요청",
                request_only=True,
                value={"text": "다음 주 화요일 수업 목요일로 옮길 수 있을까요?"},
            ),
            OpenApiExample(
                "분류 결과",
                response_only=True,
                value={
                    "label": "RESCHEDULE",
                    "label_display": "일정 변경",
                    "confidence": 0.812,
                    "is_low_confidence": False,
                    "scores": {"RESCHEDULE": 0.812, "MAKEUP": 0.104, "CANCELLATION": 0.061, "GENERAL": 0.023},
                    "truncated": False,
                    "model_version": "v2",
                },
            ),
        ],
        tags=["메시지"],
    )
    def post(self, request):
        serializer = ClassifyRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            prediction = classifier.classify(serializer.validated_data["text"])
        except classifier.MessageClassifierUnavailable:
            # 원인은 inbox.classifier가 로그에 남긴다. 응답에는 내부 경로·파일 이름을 넣지 않는다.
            raise ApiError("model_unavailable") from None
        data = {
            "label": prediction.label,
            "label_display": prediction.display,
            "confidence": prediction.confidence,
            "is_low_confidence": prediction.is_low_confidence,
            "scores": dict(sorted(prediction.scores.items(), key=lambda kv: kv[1], reverse=True)),
            "truncated": prediction.truncated,
            "model_version": prediction.model_version,
        }
        return Response(ClassifyResponseSerializer(data).data)


STUDENT_PRIVACY_NOTE = "연락처·보호자 정보·메모는 개인정보 보호를 위해 API로 제공하지 않습니다."


class StudentListView(ApiView, generics.ListAPIView):
    """수강생 목록 (#103). 웹 수강생 목록(S08)과 같은 기준: 내 수강생만, 이름순, 보관은 기본으로 숨김."""

    required_scope = scopes.READ
    serializer_class = StudentSerializer
    pagination_class = ApiPagination

    def get_queryset(self):
        params = self.filters
        qs = Student.objects.for_teacher(self.request.user)
        if params["status"] == "active":
            qs = qs.filter(is_active=True)
        elif params["status"] == "archived":
            qs = qs.filter(is_active=False)
        if params.get("q"):
            qs = qs.filter(name__icontains=params["q"])
        return qs.order_by("name", "id")

    @extend_schema(
        summary="수강생 목록",
        description=(
            "내 수강생을 이름순으로 돌려줍니다. 다른 강사의 수강생은 보이지 않습니다.\n\n"
            "- 필요 범위: `read`\n"
            "- 기본은 수강 중인 수강생만. 보관(수강 종료)한 수강생은 `status=archived` 또는 `status=all`\n"
            f"- {STUDENT_PRIVACY_NOTE}\n"
            "- 레슨권·잔여 회차는 `GET /api/v1/enrollments/?student=<번호>`로 조회합니다."
        ),
        parameters=[StudentListQuerySerializer, PageQuerySerializer],
        responses={200: StudentSerializer(many=True), **error_responses("validation_error", "not_found")},
        tags=["수강생"],
    )
    def get(self, request, *args, **kwargs):
        # 형식이 틀린 조건은 조용히 무시하지 않고 400으로 알려 준다 (에이전트가 잘못 보낸 줄 알 수 있게)
        query = StudentListQuerySerializer(data=request.query_params)
        page = PageQuerySerializer(data=request.query_params)
        errors = {}
        for serializer in (query, page):
            if not serializer.is_valid():
                errors.update(serializer.errors)
        if errors:
            raise ValidationError(errors)
        self.filters = query.validated_data
        self.page_params = page.validated_data  # ApiPagination이 원본 쿼리 대신 이 값을 쓴다 (PR #116 리뷰 P2)
        return super().get(request, *args, **kwargs)


class StudentDetailView(ApiView, generics.RetrieveAPIView):
    """수강생 상세 (#103). 내 수강생이 아니면(다른 강사·없는 번호) 똑같이 404."""

    required_scope = scopes.READ
    serializer_class = StudentSerializer

    def get_object(self):
        return get_object_or_404(Student.objects.for_teacher(self.request.user), pk=self.kwargs["pk"])

    @extend_schema(
        summary="수강생 상세",
        description=(
            "수강생 한 명의 정보를 돌려줍니다. 보관한 수강생도 조회할 수 있습니다(`is_active: false`).\n\n"
            "- 필요 범위: `read`\n"
            "- 내 수강생이 아니면 없는 번호와 똑같이 `404 not_found`\n"
            f"- {STUDENT_PRIVACY_NOTE}"
        ),
        responses={200: StudentSerializer, **error_responses("not_found")},
        tags=["수강생"],
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


SESSION_PRIVACY_NOTE = "휴강·결석 사유는 개인정보가 들어갈 수 있어 API로 제공하지 않습니다."


def _session_queryset(teacher):
    return (
        LessonSession.objects.filter(enrollment__student__teacher=teacher)
        .select_related("enrollment__student")
        .order_by("start_at", "id")
    )


def _day_start(day):
    """서울 기준 그 날짜 0시 (시간대 포함)."""
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time.min), timezone.get_current_timezone())


class SessionListView(ApiView, generics.ListAPIView):
    """일정(회차) 목록 (#104). 내 수강생의 회차만, 시작 시각 순. 기간은 서울 날짜 기준 from~to(둘 다 포함)."""

    required_scope = scopes.READ
    serializer_class = SessionSerializer
    pagination_class = ApiPagination

    def get_queryset(self):
        params = self.filters
        qs = _session_queryset(self.request.user).filter(
            start_at__gte=_day_start(params["from"]),
            start_at__lt=_day_start(params["to"] + datetime.timedelta(days=1)),
        )
        if "student" in params:
            qs = qs.filter(enrollment__student_id=params["student"])
        if "status" in params:
            qs = qs.filter(status=params["status"])
        return qs

    @extend_schema(
        summary="일정(회차) 목록",
        description=(
            "내 수강생의 회차를 시작 시각 순으로 돌려줍니다. 다른 강사의 회차는 보이지 않습니다.\n\n"
            "- 필요 범위: `read`\n"
            f"- 기간: 서울 날짜 기준 `from`~`to`(둘 다 포함). 빼면 오늘부터 {SESSION_DEFAULT_DAYS}일, "
            f"최대 {SESSION_MAX_DAYS}일\n"
            "- `student`가 내 수강생이 아니면 `404 not_found` (보관한 수강생은 조회됨)\n"
            "- 다음 수업 찾기: `student=<번호>&status=scheduled`로 조회해 `start_at`이 현재 시각 이후인 첫 회차를 "
            "고릅니다. 오늘 이미 시작했지만 완료 처리하지 않은 회차도 '예정'으로 앞에 나오므로 건너뛰고, "
            "이 쪽에 없으면 `next`를 따라가세요. `next`가 없는데도 못 찾으면 그 기간에는 다음 수업이 없으니 "
            f"`from`을 지난 `to` 다음 날로 옮겨 다시 조회하세요 (한 번에 최대 {SESSION_MAX_DAYS}일).\n"
            f"- {SESSION_PRIVACY_NOTE}"
        ),
        parameters=[SessionListQuerySerializer, PageQuerySerializer],
        responses={200: SessionSerializer(many=True), **error_responses("validation_error", "not_found")},
        tags=["일정"],
    )
    def get(self, request, *args, **kwargs):
        query = SessionListQuerySerializer(data=request.query_params)
        page = PageQuerySerializer(data=request.query_params)
        errors = {}
        for serializer in (query, page):
            if not serializer.is_valid():
                errors.update(serializer.errors)
        if errors:
            raise ValidationError(errors)
        self.filters = query.validated_data
        self.page_params = page.validated_data
        if "student" in self.filters:
            # 다른 강사·없는 수강생 번호는 빈 목록이 아니라 404 (상세 조회와 같은 기준, 존재 여부를 드러내지 않음)
            get_object_or_404(Student.objects.for_teacher(request.user), pk=self.filters["student"])
        return super().get(request, *args, **kwargs)


class SessionDetailView(ApiView, generics.RetrieveAPIView):
    """회차 상세 (#104). 내 수강생의 회차가 아니면 없는 번호와 똑같이 404."""

    required_scope = scopes.READ
    serializer_class = SessionSerializer

    def get_object(self):
        return get_object_or_404(_session_queryset(self.request.user), pk=self.kwargs["pk"])

    @extend_schema(
        summary="회차 상세",
        description=(
            "회차 한 건을 돌려줍니다.\n\n"
            "- 필요 범위: `read`\n"
            "- 내 수강생의 회차가 아니면 없는 번호와 똑같이 `404 not_found`\n"
            f"- {SESSION_PRIVACY_NOTE}"
        ),
        responses={200: SessionSerializer, **error_responses("not_found")},
        tags=["일정"],
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


ENROLLMENT_PRIVACY_NOTE = "레슨권 메모는 개인정보가 들어갈 수 있어 API로 제공하지 않습니다."


def _enrollment_queryset(teacher):
    """내 수강생의 레슨권 + 차감·잔여(웹과 같은 with_usage()) + 예정 회차 수. 레슨권 수만큼 쿼리가 늘지 않는다."""
    scheduled = (
        LessonSession.objects.filter(enrollment=OuterRef("pk"), status=LessonSession.Status.SCHEDULED)
        .order_by()
        .values("enrollment")
        .annotate(n=Count("pk"))
        .values("n")
    )
    return (
        Enrollment.objects.for_teacher(teacher)
        .select_related("student")
        .with_usage()
        .annotate(scheduled_count=Coalesce(Subquery(scheduled, output_field=IntegerField()), Value(0)))
    )


class EnrollmentListView(ApiView, generics.ListAPIView):
    """레슨권·잔여 회차 목록 (#105). 내 수강생의 레슨권만, 수강생 이름순 → 시작일 최신순. 종료는 기본으로 숨김."""

    required_scope = scopes.READ
    serializer_class = EnrollmentSerializer
    pagination_class = ApiPagination

    def get_queryset(self):
        params = self.filters
        qs = _enrollment_queryset(self.request.user)
        if params["status"] != "all":
            qs = qs.filter(status=params["status"])
        if "student" in params:
            qs = qs.filter(student_id=params["student"])
        return qs.order_by("student__name", "student_id", "-start_date", "-id")

    @extend_schema(
        summary="레슨권·잔여 회차 목록",
        description=(
            "내 수강생의 레슨권과 총·진행·잔여 회차를 돌려줍니다. 숫자는 웹 화면과 같은 계산입니다.\n\n"
            "- 필요 범위: `read`\n"
            "- 기본은 진행 중인 레슨권만. 종료한 레슨권은 `status=ended` 또는 `status=all`\n"
            "- `student`가 내 수강생이 아니면 `404 not_found` (보관한 수강생도 조회됨)\n"
            "- 진행(차감) 회차 = 완료(보강 포함) + 차감한 결석. 휴강·차감하지 않은 결석·예정은 빠집니다\n"
            "- 총 회차를 넘어 진행하면 `remaining_count`는 0, 넘은 수는 `overflow_count`. "
            "잔여가 0이 되어도 자동으로 종료하지 않습니다(`remaining_state: exhausted`)\n"
            "- 잔여 회차를 넘는 일정(웹 경고와 같은 기준): `scheduled_count > remaining_count - overflow_count`. "
            "`remaining_count`는 0에서 멈추므로 `remaining_count`와만 비교하면 초과 진행한 레슨권을 놓칩니다\n"
            f"- {ENROLLMENT_PRIVACY_NOTE}"
        ),
        parameters=[EnrollmentListQuerySerializer, PageQuerySerializer],
        responses={200: EnrollmentSerializer(many=True), **error_responses("validation_error", "not_found")},
        tags=["레슨권"],
    )
    def get(self, request, *args, **kwargs):
        query = EnrollmentListQuerySerializer(data=request.query_params)
        page = PageQuerySerializer(data=request.query_params)
        errors = {}
        for serializer in (query, page):
            if not serializer.is_valid():
                errors.update(serializer.errors)
        if errors:
            raise ValidationError(errors)
        self.filters = query.validated_data
        self.page_params = page.validated_data
        if "student" in self.filters:
            # 다른 강사·없는 수강생 번호는 빈 목록이 아니라 404 (일정 조회와 같은 기준)
            get_object_or_404(Student.objects.for_teacher(request.user), pk=self.filters["student"])
        return super().get(request, *args, **kwargs)


class EnrollmentDetailView(ApiView, generics.RetrieveAPIView):
    """레슨권 상세 (#105). 내 수강생의 레슨권이 아니면 없는 번호와 똑같이 404. 종료한 레슨권도 조회."""

    required_scope = scopes.READ
    serializer_class = EnrollmentSerializer

    def get_object(self):
        return get_object_or_404(_enrollment_queryset(self.request.user), pk=self.kwargs["pk"])

    @extend_schema(
        summary="레슨권 상세",
        description=(
            "레슨권 한 건과 잔여 회차를 돌려줍니다. 종료한 레슨권도 조회할 수 있습니다.\n\n"
            "- 필요 범위: `read`\n"
            "- 내 수강생의 레슨권이 아니면 없는 번호와 똑같이 `404 not_found`\n"
            f"- {ENROLLMENT_PRIVACY_NOTE}"
        ),
        responses={200: EnrollmentSerializer, **error_responses("not_found")},
        tags=["레슨권"],
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)
