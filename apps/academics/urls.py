from django.urls import path
from . import views

app_name = 'academics'

urlpatterns = [
    path('subject-bank/', views.subject_bank_manager, name='subject-bank'),
    path('subject-bank/create/', views.create_subject, name='create-subject'),
    path('subject-bank/edit/<int:subject_id>/', views.edit_subject, name='edit-subject'),
    path('subject-bank/delete/<int:subject_id>/', views.delete_subject, name='delete-subject'),
    path('subject-bank/toggle/<int:master_id>/', views.toggle_subject_offering, name='toggle-subject'),
    path('subject-bank/bulk-core/<str:level_cat>/', views.bulk_activate_core, name='bulk-core'),
]
