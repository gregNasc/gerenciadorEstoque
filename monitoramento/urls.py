from .instalacoes import painel
from django.urls import path

from monitoramento import central_views, views


app_name = 'monitoramento'

urlpatterns = [
    path("instalacoes/", painel, name="instalacoes"),
    path('', central_views.central, name='central'),
    path('dados/', central_views.central_dados, name='central_dados'),
    path(
        'operacoes/<int:inventario_id>/',
        central_views.operacao_detalhe,
        name='operacao_detalhe',
    ),
    path(
        'operacoes/<int:inventario_id>/historico/',
        central_views.operacao_historico,
        name='operacao_historico',
    ),
    path('notebooks/', central_views.notebooks, name='notebooks'),
    path('pendencias/', central_views.pendencias, name='pendencias'),
    path('ocorrencias/', central_views.ocorrencias, name='ocorrencias'),
    path(
        'ocorrencias/<int:ocorrencia_id>/ciencia/',
        central_views.ocorrencia_ciencia,
        name='ocorrencia_ciencia',
    ),
    path('api/v1/identificacao/', views.identificacao, name='identificacao'),
    path('api/v1/heartbeat/', views.heartbeat, name='heartbeat'),
    path('api/v1/leituras/', views.leituras, name='leituras'),
]
