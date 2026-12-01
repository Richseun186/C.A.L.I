from django.urls import path
from django.contrib.auth.views import LogoutView
from django.urls import reverse_lazy

app_name = 'accounts'

urlpatterns = [
    path('logout/', LogoutView.as_view(next_page=reverse_lazy('portal:landing')), name='logout'),
]
