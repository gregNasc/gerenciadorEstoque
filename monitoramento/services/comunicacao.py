from datetime import timedelta

from django.utils import timezone


class StatusComunicacao:
    ONLINE = 'ONLINE'
    ATRASADA = 'ATRASADA'
    OFFLINE = 'OFFLINE'
    SEM_CONTATO = 'SEM_CONTATO'


class StatusExibicao:
    ONLINE = StatusComunicacao.ONLINE
    ATRASADA = StatusComunicacao.ATRASADA
    OFFLINE = StatusComunicacao.OFFLINE
    AGUARDANDO_INICIO = 'AGUARDANDO_INICIO'
    FINALIZADO = 'FINALIZADO'


LIMITE_ONLINE = timedelta(minutes=2)
LIMITE_ATRASADA = timedelta(minutes=5)


def classificar_comunicacao(*, ultimo_contato, agora=None):
    """Classifica somente a comunicação, independentemente da operação."""
    if ultimo_contato is None:
        return StatusComunicacao.SEM_CONTATO
    agora = agora or timezone.now()
    atraso = max(agora - ultimo_contato, timedelta(0))
    if atraso <= LIMITE_ONLINE:
        return StatusComunicacao.ONLINE
    if atraso <= LIMITE_ATRASADA:
        return StatusComunicacao.ATRASADA
    return StatusComunicacao.OFFLINE


def classificar_estado_exibicao(
    *, ultimo_contato, possui_leitura, finalizado, agora=None,
):
    """Combina os estados apenas para apresentação, sem perder o diagnóstico bruto."""
    if finalizado:
        return StatusExibicao.FINALIZADO
    if not possui_leitura:
        return StatusExibicao.AGUARDANDO_INICIO
    status = classificar_comunicacao(
        ultimo_contato=ultimo_contato,
        agora=agora,
    )
    if status == StatusComunicacao.SEM_CONTATO:
        return StatusExibicao.OFFLINE
    return status


def alerta_comunicacao_critico(status, *, finalizado):
    return bool(not finalizado and status == StatusComunicacao.OFFLINE)
