import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID

from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime


VERSAO_ESQUEMA = 1
MAX_BODY_BYTES = 65_536
MAX_MUDANCAS = 150
MAX_TAMANHO_MUDANCA = 2_000

CAMPOS_OPERACIONAIS = frozenset({
    'Status Collect',
    'Progresso estimado',
    'Cadastro',
    'Início',
    'Divergências e Não Contados',
    'Indicador do Collect',
    'Envio à OXXO',
    'Envio original',
    'Finalização',
    'Arquivo Final local',
    'Arquivo do ciclo',
    'TAGs fechadas / mapeadas',
    'Eliminadas',
    'Transmissões',
    'Coletores',
    'Conferentes',
    'Última transmissão',
    'Verificação do cadastro',
    'Cadastro × TXT',
    'Sequência OXXO',
    'Sequência importada',
    'Loja importada',
    'Presença por nome',
    'Pastas obrigatórias',
    'Arquivos finais por nome',
    'Relatórios presentes',
    'Pastas presentes',
    'Arquivos finais presentes',
    'Resumo Divergências',
    'Resumo Final',
    'Ruptura Geral',
    'Top Ganhos e Perdas',
    'Total de Peças',
    'Arquivos de outra loja',
    'Outros arquivos',
    'Atenção',
    'Regra OXXO',
    'Uso em outra base',
    'Base responsável pelo inventário',
    'Lembrete de base',
    'Carga dos coletores',
    'Carga · arquivos',
    'Carga · MC-65',
    'Carga · Android',
    'Carga · última alteração',
    'Carga · registros',
    'Carga · consistência',
    'Carga · atualidade',
    'Carga · geração observada',
    'Carga · vínculo operacional',
    'Carga · transferência física',
    'Carga · motivo',
})

CAMPOS_PROIBIDOS = re.compile(
    r'(senha|password|token|credencial|matr[ií]cula|cpf|e-?mail)',
    re.IGNORECASE,
)


class ErroContrato(ValueError):
    def __init__(self, codigo, mensagem, *, status=400):
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem
        self.status = status


@dataclass(frozen=True, slots=True)
class EventoValidado:
    evento: UUID
    versao_esquema: int
    numero_serie: str
    tipo: str
    observado_em: datetime
    ordem_origem: int
    loja: str
    data_operacional: date
    ciclo: int
    sequencia_oxxo: str
    dados: dict
    mudancas: list[str]
    canonico: dict


def carregar_json(request):
    if request.content_type != 'application/json':
        raise ErroContrato('content_type_invalido', 'Use application/json.')
    if len(request.body) > MAX_BODY_BYTES:
        raise ErroContrato('corpo_muito_grande', 'O corpo excede o limite permitido.', status=413)
    try:
        payload = json.loads(request.body)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ErroContrato('json_invalido', 'JSON inválido.') from exc
    if not isinstance(payload, dict):
        raise ErroContrato('json_invalido', 'O corpo deve ser um objeto JSON.')
    return payload


def validar_identificacao(payload):
    permitidos = {'versao_esquema', 'numero_serie', 'versao_agente'}
    if set(payload) - permitidos:
        raise ErroContrato('campo_desconhecido', 'A identificação contém campos desconhecidos.')
    versao = payload.get('versao_esquema')
    if versao != VERSAO_ESQUEMA:
        raise ErroContrato('versao_incompativel', 'Versão do esquema incompatível.', status=422)
    serie = str(payload.get('numero_serie') or '').strip().upper()
    versao_agente = str(payload.get('versao_agente') or '').strip()
    if not serie or len(serie) > 100 or len(versao_agente) > 40:
        raise ErroContrato('identificacao_invalida', 'Identificação inválida.')
    return serie, versao_agente


def _validar_dados(dados):
    if not isinstance(dados, dict) or len(dados) > len(CAMPOS_OPERACIONAIS):
        raise ErroContrato('dados_invalidos', 'Campos operacionais inválidos.')
    normalizados = {}
    for chave, valor in dados.items():
        if not isinstance(chave, str) or chave not in CAMPOS_OPERACIONAIS:
            raise ErroContrato('campo_nao_permitido', 'Campo operacional não permitido.')
        if CAMPOS_PROIBIDOS.search(chave):
            raise ErroContrato('campo_sensivel', 'O corpo contém campo não permitido.')
        if valor is not None and type(valor) not in (str, int, float, bool):
            raise ErroContrato('valor_invalido', 'Valor operacional inválido.')
        if len(str(valor or '')) > 1_500:
            raise ErroContrato('valor_muito_grande', 'Valor operacional muito grande.')
        normalizados[chave] = valor
    status = str(normalizados.get('Status Collect') or '').strip().upper()
    if status not in {'ABERTO', 'FINALIZADO'}:
        raise ErroContrato('status_collect_invalido', 'Status Collect inválido.')
    normalizados['Status Collect'] = status
    return normalizados


def validar_evento(payload, *, agora=None):
    obrigatorios = {
        'evento', 'versao_esquema', 'numero_serie', 'tipo', 'observado_em',
        'ordem_origem', 'loja', 'data_operacional', 'ciclo', 'dados', 'mudancas',
    }
    permitidos = obrigatorios | {'sequencia_oxxo'}
    if set(payload) != obrigatorios | (set(payload) & {'sequencia_oxxo'}):
        desconhecidos = set(payload) - permitidos
        codigo = 'campo_desconhecido' if desconhecidos else 'campo_obrigatorio_ausente'
        raise ErroContrato(codigo, 'Contrato do evento inválido.')
    if payload.get('versao_esquema') != VERSAO_ESQUEMA:
        raise ErroContrato('versao_incompativel', 'Versão do esquema incompatível.', status=422)
    try:
        evento = UUID(str(payload['evento']))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ErroContrato('uuid_invalido', 'UUID inválido.') from exc
    serie = str(payload['numero_serie'] or '').strip().upper()
    if not serie or len(serie) > 100:
        raise ErroContrato('serie_invalida', 'S/N inválido.')
    tipo = str(payload['tipo'] or '').strip().upper()
    if tipo not in {'LEITURA', 'EVENTO'}:
        raise ErroContrato('tipo_invalido', 'Tipo de evento inválido.')
    observado = parse_datetime(str(payload['observado_em']))
    agora = agora or timezone.now()
    if observado is None or timezone.is_naive(observado):
        raise ErroContrato('horario_invalido', 'Horário observado deve conter fuso.')
    if observado > agora + timedelta(minutes=5):
        raise ErroContrato('relogio_adiantado', 'Horário observado está no futuro.')
    ordem = payload['ordem_origem']
    ciclo = payload['ciclo']
    if type(ordem) is not int or ordem < 1:
        raise ErroContrato('ordem_invalida', 'Ordem de origem inválida.')
    if type(ciclo) is not int or ciclo < 1:
        raise ErroContrato('ciclo_invalido', 'Ciclo inválido.')
    loja = str(payload['loja'] or '').strip()
    if not re.fullmatch(r'[0-9]{1,50}', loja):
        raise ErroContrato('loja_invalida', 'Código de loja inválido.')
    data_operacional = parse_date(str(payload['data_operacional']))
    if data_operacional is None:
        raise ErroContrato('data_operacional_invalida', 'Data operacional inválida.')
    sequencia = str(payload.get('sequencia_oxxo') or '').strip()
    if sequencia and not re.fullmatch(r'[0-9]{1,50}', sequencia):
        raise ErroContrato('sequencia_invalida', 'Sequência OXXO inválida.')
    mudancas = payload['mudancas']
    if (
        not isinstance(mudancas, list)
        or len(mudancas) > MAX_MUDANCAS
        or not all(
            isinstance(item, str) and len(item) <= MAX_TAMANHO_MUDANCA
            for item in mudancas
        )
    ):
        raise ErroContrato('mudancas_invalidas', 'Lista de mudanças inválida.')
    dados = _validar_dados(payload['dados'])
    canonico = {
        'evento': str(evento),
        'versao_esquema': VERSAO_ESQUEMA,
        'numero_serie': serie,
        'tipo': tipo,
        'observado_em': observado.isoformat(),
        'ordem_origem': ordem,
        'loja': loja,
        'data_operacional': data_operacional.isoformat(),
        'ciclo': ciclo,
        'sequencia_oxxo': sequencia,
        'dados': dados,
        'mudancas': list(mudancas),
    }
    return EventoValidado(
        evento=evento,
        versao_esquema=VERSAO_ESQUEMA,
        numero_serie=serie,
        tipo=tipo,
        observado_em=observado,
        ordem_origem=ordem,
        loja=loja,
        data_operacional=data_operacional,
        ciclo=ciclo,
        sequencia_oxxo=sequencia,
        dados=dados,
        mudancas=list(mudancas),
        canonico=canonico,
    )
