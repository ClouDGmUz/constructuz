from django.urls import path

from .views import AccessRequestCreateView

app_name = "onboarding"

urlpatterns = [
    path("requests/", AccessRequestCreateView.as_view(), name="request-create"),
]
