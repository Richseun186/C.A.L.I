from django.urls import path
from . import views

app_name = 'finance'

urlpatterns = [
    path('fees/<int:student_id>/toggle/', views.toggle_fee_clearance, name='toggle-clearance'),
]
