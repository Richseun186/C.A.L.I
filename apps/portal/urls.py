from django.urls import path
from . import views

app_name = 'portal'

urlpatterns = [
    path('', views.landing_view, name='landing'),
    path('login/', views.portal_login_view, name='login'),
    path('dashboard/', views.dashboard_view, name='dashboard'),
    path('students/', views.student_directory_view, name='students'),
    path('students/enroll/', views.student_enroll_view, name='enroll-student'),
    path('teachers/', views.teacher_directory_view, name='teachers'),
    path('teachers/<uuid:teacher_id>/signature/', views.update_teacher_signature_view, name='teacher-signature'),
    path('teachers/<uuid:teacher_id>/edit/', views.update_teacher_view, name='teacher-edit'),
    path('teachers/<uuid:teacher_id>/delete/', views.delete_teacher_view, name='teacher-delete'),
    path('settings/', views.school_settings_view, name='settings'),
    path('promotion/', views.promotion_view, name='promotion'),
    path('classes/', views.class_directory_view, name='classes'),
    path('lockout/', views.lockout_view, name='lockout'),
]

