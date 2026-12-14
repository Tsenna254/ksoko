# market/backends.py
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth import get_user_model

class CaseInsensitiveModelBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        UserModel = get_user_model()

        if username is None:
            username = kwargs.get(UserModel.USERNAME_FIELD)

        if username is None or password is None:
            return None

        try:
            # Use __iexact to ignore case differences (e.g., "JohnDoe" == "johndoe")
            # We use filter().first() instead of get() to safely handle any existing duplicates in the DB
            user = UserModel._default_manager.filter(username__iexact=username).first()
        except UserModel.DoesNotExist:
            user = None

        if user is None:
            # Run the default password hasher once to reduce the timing
            # difference between an existing and a nonexistent user (security best practice).
            UserModel().set_password(password)
            return None

        # check_password strictly checks the password case-sensitively
        if user.check_password(password) and self.user_can_authenticate(user):
            return user
        return None