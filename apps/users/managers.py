"""Manager for the phone-identified user model."""

from django.contrib.auth.base_user import BaseUserManager

from apps.core.phone import normalize_phone


class UserManager(BaseUserManager):
    """Creates users keyed by an E.164 phone number.

    Telegram-authenticated accounts have no password: passing ``password=None``
    stores an unusable password so :meth:`~django.contrib.auth.models.User.check_password`
    can never succeed for them.
    """

    use_in_migrations = True

    def _create_user(self, phone, password, **extra_fields):
        if not phone:
            raise ValueError("Users must have a phone number.")
        phone = normalize_phone(phone)
        email = extra_fields.pop("email", None)
        user = self.model(
            phone=phone, email=self.normalize_email(email) if email else None, **extra_fields
        )
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save(using=self._db)
        return user

    def create_user(self, phone, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        return self._create_user(phone, password, **extra_fields)

    def create_superuser(self, phone, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_phone_verified", True)
        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True.")
        if not password:
            raise ValueError("Superuser must have a password so the admin stays reachable.")
        return self._create_user(phone, password, **extra_fields)

    def get_by_natural_key(self, username):
        return self.get(phone=normalize_phone(username))
