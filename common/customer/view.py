from rest_framework.generics import GenericAPIView
from authflow.permissions import IsCustomer, IsNotSuspended
from authflow.authentication import CustomCustomerAuth
# from django.http import Http404
from accounts.models import CustomerProfile
from rest_framework.exceptions import NotFound


class BaseCustomerAPIView(GenericAPIView):
    authentication_classes = [CustomCustomerAuth]
    permission_classes = [IsCustomer, IsNotSuspended]

    def get_customer_profile(self, request) -> CustomerProfile:
        try:
            return request.user.customer_profile
        except CustomerProfile.DoesNotExist:
            raise NotFound("Customer profile not found")
