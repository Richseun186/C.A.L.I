from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from django.views.generic import TemplateView

# School-branded labels for the built-in management console.
admin.site.site_header = 'CALI Schools Administration'
admin.site.site_title = 'CALI Schools Admin'
admin.site.index_title = 'School Data Management'

urlpatterns = [
    path('robots.txt', TemplateView.as_view(template_name='robots.txt', content_type='text/plain')),
    path('admin/', admin.site.urls),
    path('', include('apps.portal.urls', namespace='portal')),
    path('accounts/', include('apps.accounts.urls', namespace='accounts')),
    path('academics/', include('apps.academics.urls', namespace='academics')),
    path('assessments/', include('apps.assessments.urls', namespace='assessments')),
    path('results/', include('apps.results.urls', namespace='results')),
    path('finance/', include('apps.finance.urls', namespace='finance')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
