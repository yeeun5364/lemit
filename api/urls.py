from django.contrib.auth.decorators import login_not_required
from django.urls import path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from api import views

app_name = "api"

urlpatterns = [
    path("v1/me/", views.MeView.as_view(), name="me"),
    path("v1/messages/classify/", views.ClassifyView.as_view(), name="classify"),
    path("v1/students/", views.StudentListView.as_view(), name="student_list"),
    path("v1/students/<int:pk>/", views.StudentDetailView.as_view(), name="student_detail"),
    path("v1/enrollments/", views.EnrollmentListView.as_view(), name="enrollment_list"),
    path("v1/enrollments/<int:pk>/", views.EnrollmentDetailView.as_view(), name="enrollment_detail"),
    path("v1/sessions/", views.SessionListView.as_view(), name="session_list"),
    path("v1/sessions/<int:pk>/", views.SessionDetailView.as_view(), name="session_detail"),
    # 문서 (공개, 키 불필요)
    path("schema/", login_not_required(SpectacularAPIView.as_view()), name="schema"),
    path("docs/", login_not_required(SpectacularSwaggerView.as_view(url_name="api:schema")), name="docs"),
    path("docs/errors/", views.error_docs, name="error_docs"),
]
