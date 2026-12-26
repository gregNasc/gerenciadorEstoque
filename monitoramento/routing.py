from django.urls import path

from monitoramento.consumers import CentralMonitoramentoConsumer


websocket_urlpatterns = [
    path('ws/monitoramento/', CentralMonitoramentoConsumer.as_asgi()),
]
