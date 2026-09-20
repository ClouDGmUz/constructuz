"""SMS routes.

The callback sits at the top level rather than under a team: the caller is a
gateway that knows about a phone number and nothing about our tenancy. Its
provider segment is the registry key from ``settings.SMS_PROVIDERS``, so a new
gateway needs no route of its own.
"""

from django.urls import path

from .views import DeliveryCallbackView

app_name = "sms"

urlpatterns = [
    path("callbacks/<slug:provider>/", DeliveryCallbackView.as_view(), name="callback"),
]
