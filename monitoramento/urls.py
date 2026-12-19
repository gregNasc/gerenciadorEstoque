from django.urls import path

from monitoramento import views


app_name = 'monitoramento'

urlpatterns = [
    path('api/v1/identificacao/', views.identificacao, name='identificacao'),
    path('api/v1/heartbeat/', views.heartbeat, name='heartbeat'),
    path('api/v1/leituras/', views.leituras, name='leituras'),
]
