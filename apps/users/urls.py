from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView, TokenVerifyView

from .views import (
    LoginView,
    LogoutView,
    MeView,
    PhoneLoginPollView,
    PhoneLoginStartView,
    PhoneLoginVerifyView,
    SetPasswordView,
)

app_name = "users"

urlpatterns = [
    # Telegram phone login
    path("phone/start/", PhoneLoginStartView.as_view(), name="phone-start"),
    path("phone/poll/", PhoneLoginPollView.as_view(), name="phone-poll"),
    path("phone/verify/", PhoneLoginVerifyView.as_view(), name="phone-verify"),
    # Password login (opt-in, mainly staff)
    path("login/", LoginView.as_view(), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("refresh/", TokenRefreshView.as_view(), name="token-refresh"),
    path("verify/", TokenVerifyView.as_view(), name="token-verify"),
    # Profile
    path("me/", MeView.as_view(), name="me"),
    path("password/set/", SetPasswordView.as_view(), name="password-set"),
]
