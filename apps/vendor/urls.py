from django.urls import path

from .views import LicenceView, StatusView

app_name = "vendor"

# No trailing slashes: the hub signs and calls "/status" and "/licences/<id>"
# exactly (docs/CONTRACT.md), and APPEND_SLASH cannot redirect a PUT.

urlpatterns = [
    path("status", StatusView.as_view(), name="status"),
    path("licences/<uuid:team_pk>", LicenceView.as_view(), name="licence"),
]
