from django.db.models.functions import TruncMonth
from django.db.models import (Q, Sum, F)
from django.http import HttpResponse
from insumos.models import ConsumoInsumo
from insumos.models import (
    AtivoInsumoIndividualizado,
    AlteracaoCalendario,
    ChecklistDiario,
    ChecklistEquipamentoQuantidade,
    Insumo,
    Inventario,
    MovimentacaoInsumo,
    LoteEpi,
    SolicitacaoInsumo,
)
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from insumos.models import Insumo
from insumos.forms import (InsumoForm, CadastroInsumoForm)
from insumos.services.movimentacao_service import MovimentacaoService
from insumos.services.checklist_catalog_service import ChecklistCatalogService
from decimal import Decimal
from django.http import JsonResponse
from estoque.models import Equipamento, Produto
from insumos.models import LoteTag, RoloTag
from insumos.forms import FiltroEstoqueInsumoForm, InventarioForm
from django.db import transaction
from django.utils import timezone
from estoque.decorators import role_required
import openpyxl
import unicodedata
import calendar
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import Paginator
from django.utils.dateparse import parse_date
from django.utils.timezone import make_aware
from datetime import datetime, date, time
from insumos.models import Inventario, Cliente
from estoque.models import Base, Empresa
from estoque.models import Comunicado
from django.contrib.auth.models import User
from insumos.services.checklist_service import ChecklistService
from insumos.services.movimentacao_service import MovimentacaoService
from collections import defaultdict
from io import BytesIO
from pathlib import Path
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from estoque.policies.compras import ComprasAccessPolicy
from estoque.security import secure_queryset
from insumos.policies import InsumosTenantPolicy
from integracao.scopes import IntegrationExecutionScope
from integracao.clients.caepi import CaepiLookupStatus
from integracao.services.caepi_service import CaepiService
from estoque.services.sick_service import SickService


def _permissao_ou_perfil(user, permissao, *roles):
    perfil = getattr(user, 'perfil', None)
    return bool(
        user.is_superuser
        or user.has_perm(permissao)
        or (perfil and perfil.role in roles)
    )


def _pode_acessar_checklist(user, checklist):
    return InsumosTenantPolicy.can_access_base(
        user,
        checklist.inventario.base,
        resource=InsumosTenantPolicy.CHECKLISTS,
    )


def _situacao_ca_para_exibicao(certificado):
    """Normaliza a situação do CA, inclusive em bases legadas com mojibake."""
    situacao = (certificado.situacao_oficial or '').strip().upper()
    normalizada = unicodedata.normalize('NFKD', situacao)
    normalizada = ''.join(
        caractere for caractere in normalizada
        if not unicodedata.combining(caractere)
    )
    normalizada = normalizada.replace('\ufffd', '')

    for codigo in ('VENCIDO', 'CANCELADO', 'SUSPENSO'):
        if codigo in normalizada:
            return 'invalido', codigo
    if certificado.validade_ca and certificado.validade_ca < timezone.localdate():
        return 'invalido', 'VENCIDO'
    if normalizada == 'VALIDO' or (
        normalizada.startswith('V') and normalizada.endswith('LIDO')
    ):
        return 'valido', 'VÁLIDO'
    return 'atencao', situacao or 'Não consultada'


@login_required
@require_POST
@role_required('admin', 'gestor')
def marcar_ativo_insumo_sick(request, ativo_id):
    ativo = get_object_or_404(
        InsumosTenantPolicy.individualized_assets(
            request.user,
            AtivoInsumoIndividualizado.objects.select_related(
                'base__empresa', 'insumo'
            ),
            action=InsumosTenantPolicy.MOVE,
        ),
        pk=ativo_id,
    )
    try:
        sick = SickService.marcar_ativo_insumo_como_sick(
            ativo_insumo_id=ativo.pk,
            usuario=request.user,
            categoria=request.POST.get('categoria'),
            motivo=request.POST.get('motivo'),
            observacao=request.POST.get('observacao'),
        )
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))
        return redirect('insumos:estoque_insumos')
    messages.success(request, 'Unidade reutilizável encaminhada ao fluxo SICK.')
    return redirect(
        f"{reverse('estoque:sick')}?etapa={sick.etapa}&sick={sick.pk}#sick-{sick.pk}"
    )


@login_required
@require_GET
def consultar_ca_epi(request):
    if not ComprasAccessPolicy.pode_gerenciar_catalogo(request.user):
        raise PermissionDenied('Sem permissao para consultar certificados CA.')

    numero_ca = (request.GET.get('numero_ca') or '').strip()
    try:
        resultado = CaepiService().consultar(numero_ca)
    except ValueError as exc:
        return JsonResponse({'ok': False, 'detail': str(exc)}, status=400)

    return JsonResponse({
        'ok': resultado.status == CaepiLookupStatus.FOUND,
        'status': resultado.status.value,
        'numero_ca': resultado.numero_ca,
        'validade_ca': (
            resultado.validade_ca.isoformat() if resultado.validade_ca else ''
        ),
        'fabricante_importador': resultado.fabricante_importador,
        'produto': resultado.produto,
        'situacao': resultado.situacao,
        'natureza': resultado.natureza,
        'descricao': resultado.descricao,
        'marca': resultado.marca,
        'referencia': resultado.referencia,
        'cor': resultado.cor,
        'aprovado_para': resultado.aprovado_para,
        'restricao': resultado.restricao,
        'observacao_analise': resultado.observacao_analise,
        'numero_laudo': resultado.numero_laudo,
        'norma': resultado.norma,
        'catalogo_publicado_em': (
            resultado.catalogo_publicado_em.isoformat()
            if resultado.catalogo_publicado_em else ''
        ),
        'ocorrencias': resultado.ocorrencias,
        'source': resultado.source,
        'detail': resultado.detail,
        'consulta_oficial_url': (
            'https://caepi.trabalho.gov.br/internet/ConsultaCAInternet.aspx'
            f'?txtNumeroCA={resultado.numero_ca}'
        ),
    })

@login_required
@role_required('admin', 'gestor', 'operador')
def estoque_insumos(request):
    empresa_id = (request.GET.get('empresa') or '').strip()
    base_id = (request.GET.get('base') or '').strip()


    # ESCOPO DE BASES PERMITIDAS PARA O USUÁRIO
    bases_disponiveis_qs = InsumosTenantPolicy.bases(
        request.user,
        resource=InsumosTenantPolicy.SUPPLIES,
        queryset=Base.objects.select_related('empresa'),
    ).order_by('empresa__nome', 'nome')

    bases_disponiveis = list(bases_disponiveis_qs)
    total_bases_disponiveis = len(bases_disponiveis)

    exibir_filtros = (
        request.user.is_superuser or total_bases_disponiveis > 1
    )


    # EMPRESAS QUE PODEM SER EXIBIDAS NO FILTRO
    empresas = sorted(
        {
            base.empresa_id: base.empresa
            for base in bases_disponiveis
        }.values(),
        key=lambda empresa: empresa.nome,
    )


    # BASES UTILIZADAS NA CONSULTA
    bases_consulta = bases_disponiveis
    aguardando_filtro_base = False

    if exibir_filtros:
        if empresa_id:
            bases_consulta = [
                base for base in bases_consulta
                if str(base.empresa_id) == empresa_id
            ]

        if base_id:
            bases_consulta = [
                base for base in bases_consulta
                if str(base.id) == base_id
            ]
        else:
            # Evita materializar o estoque consolidado de dezenas de bases e
            # gerar uma página muito grande. A consulta operacional exige uma
            # base explícita quando o usuário possui mais de uma opção.
            bases_consulta = []
            aguardando_filtro_base = True

    else:
        # Com uma única base, ignora filtros enviados pela URL.
        empresa_id = ''
        base_id = ''

    # Uma única agregação substitui duas consultas para cada combinação
    # base/insumo. Somente pares com movimentação e saldo positivo são
    # materializados para o template.
    bases_por_id = {base.id: base for base in bases_consulta}
    saldos_agregados = list(
        MovimentacaoInsumo.objects
        .filter(
            base_id__in=bases_por_id,
            insumo__ativo=True,
        )
        .values('base_id', 'insumo_id')
        .annotate(
            entradas=Sum(
                'quantidade',
                filter=Q(tipo__in=[
                    'ENTRADA', 'DEVOLUCAO', 'AJUSTE_ENTRADA',
                ]),
            ),
            saidas=Sum(
                'quantidade',
                filter=Q(tipo__in=[
                    'SAIDA', 'PERDA', 'AJUSTE_SAIDA',
                ]),
            ),
        )
    )

    saldos_positivos = []
    insumos_ids = set()
    for agregado in saldos_agregados:
        saldo = (
            (agregado['entradas'] or Decimal('0')) -
            (agregado['saidas'] or Decimal('0'))
        )
        if saldo > 0:
            agregado['saldo'] = saldo
            saldos_positivos.append(agregado)
            insumos_ids.add(agregado['insumo_id'])

    insumos_por_id = {
        insumo.id: insumo
        for insumo in (
            Insumo.objects
            .filter(id__in=insumos_ids, ativo=True)
            .select_related('categoria')
        )
    }

    lotes_epi_por_par = defaultdict(list)
    epi_ids = {
        insumo.id for insumo in insumos_por_id.values()
        if insumo.natureza == Insumo.Natureza.EPI
    }
    for lote in LoteEpi.objects.filter(
            base_id__in=bases_por_id,
            produto_epi__insumo_id__in=epi_ids,
            ativo=True,
        ).select_related('certificado', 'variante', 'produto_epi') if epi_ids else ():
        lotes_epi_por_par[(lote.base_id, lote.produto_epi.insumo_id)].append(lote)

    ativos_por_par = defaultdict(list)
    individualizados_ids = {
        insumo.id for insumo in insumos_por_id.values()
        if (
            insumo.natureza == Insumo.Natureza.REUTILIZAVEL
            or insumo.forma_controle == Insumo.FormaControle.INDIVIDUALIZADO
        )
    }
    for ativo in AtivoInsumoIndividualizado.objects.filter(
            base_id__in=bases_por_id,
            insumo_id__in=individualizados_ids,
        ).order_by('insumo__descricao', 'patrimonio') if individualizados_ids else ():
        ativos_por_par[(ativo.base_id, ativo.insumo_id)].append(ativo)

    # O saldo geral precisa ser reconciliável com os detalhes exibidos no
    # modal. Calculamos, em uma única consulta, o saldo associado a cada
    # lote/CA de EPI e a cada patrimônio operacional.
    saldos_por_lote = {}
    saldos_por_ativo = {}
    ids_com_detalhamento = epi_ids | individualizados_ids
    if ids_com_detalhamento:
        movimentos_vinculados = (
            MovimentacaoInsumo.objects
            .filter(
                base_id__in=bases_por_id,
                insumo_id__in=ids_com_detalhamento,
            )
            .filter(
                Q(lote_epi_id__isnull=False)
                | Q(ativo_individualizado_id__isnull=False)
            )
            .values(
                'base_id', 'insumo_id',
                'lote_epi_id', 'ativo_individualizado_id',
            )
            .annotate(
                entradas=Sum(
                    'quantidade',
                    filter=Q(tipo__in=[
                        'ENTRADA', 'DEVOLUCAO', 'AJUSTE_ENTRADA',
                    ]),
                ),
                saidas=Sum(
                    'quantidade',
                    filter=Q(tipo__in=[
                        'SAIDA', 'PERDA', 'AJUSTE_SAIDA',
                    ]),
                ),
            )
        )
        for movimento in movimentos_vinculados:
            saldo_vinculado = (
                (movimento['entradas'] or Decimal('0'))
                - (movimento['saidas'] or Decimal('0'))
            )
            if movimento['lote_epi_id']:
                saldos_por_lote[movimento['lote_epi_id']] = saldo_vinculado
            if movimento['ativo_individualizado_id']:
                saldos_por_ativo[
                    movimento['ativo_individualizado_id']
                ] = saldo_vinculado

    estoque = []
    for agregado in saldos_positivos:
        base = bases_por_id.get(agregado['base_id'])
        insumo = insumos_por_id.get(agregado['insumo_id'])
        if base is None or insumo is None:
            continue
        lotes_epi = lotes_epi_por_par.get((base.id, insumo.id), [])
        resumo_ca = {}
        total_lotes_epi = Decimal('0')
        for lote in lotes_epi:
            if lote.certificado_id:
                (
                    lote.situacao_visual,
                    lote.situacao_exibicao,
                ) = _situacao_ca_para_exibicao(lote.certificado)
            else:
                lote.situacao_visual = 'atencao'
                lote.situacao_exibicao = 'Não consultada'
            lote.quantidade_estoque = max(
                saldos_por_lote.get(lote.id, Decimal('0')),
                Decimal('0'),
            )
            total_lotes_epi += lote.quantidade_estoque
            numero_ca = (
                lote.certificado.numero_ca
                if lote.certificado_id
                else 'Não informado'
            )
            dados_ca = resumo_ca.setdefault(
                numero_ca,
                {
                    'numero_ca': numero_ca,
                    'quantidade': Decimal('0'),
                    'situacao_oficial': (
                        lote.situacao_exibicao
                    ),
                    'situacao_visual': lote.situacao_visual,
                    'validade_ca': (
                        lote.certificado.validade_ca
                        if lote.certificado_id else None
                    ),
                    'tamanhos': {},
                },
            )
            dados_ca['quantidade'] += lote.quantidade_estoque
            tamanho = (
                (lote.variante.tamanho or lote.variante.nome)
                if lote.variante_id else 'Não informado'
            )
            dados_ca['tamanhos'][tamanho] = (
                dados_ca['tamanhos'].get(tamanho, Decimal('0'))
                + lote.quantidade_estoque
            )

        resumo_ca_epi = []
        for numero_ca in sorted(resumo_ca):
            dados_ca = resumo_ca[numero_ca]
            dados_ca['tamanhos'] = [
                {'tamanho': tamanho, 'quantidade': quantidade}
                for tamanho, quantidade in sorted(
                    dados_ca['tamanhos'].items(),
                )
            ]
            resumo_ca_epi.append(dados_ca)

        ativos_individualizados = ativos_por_par.get(
            (base.id, insumo.id), [],
        )
        total_ativos_individualizados = Decimal('0')
        for ativo in ativos_individualizados:
            # Registros legados podem ter sido criados antes do vínculo da
            # movimentação ao patrimônio. Nesse caso, uma unidade ativa é a
            # representação mais fiel do cadastro individualizado.
            ativo.quantidade_estoque = max(
                saldos_por_ativo.get(
                    ativo.id,
                    Decimal('1') if ativo.ativo else Decimal('0'),
                ),
                Decimal('0'),
            )
            total_ativos_individualizados += ativo.quantidade_estoque

        estoque.append({
            'base': base,
            'insumo': insumo,
            'saldo': agregado['saldo'],
            'minimo': insumo.estoque_minimo,
            'critico': agregado['saldo'] <= insumo.estoque_minimo,
            'lotes_epi': lotes_epi,
            'resumo_ca_epi': resumo_ca_epi,
            'total_lotes_epi': total_lotes_epi,
            'saldo_sem_ca': agregado['saldo'] - total_lotes_epi,
            'ativos_individualizados': ativos_individualizados,
            'total_ativos_individualizados': total_ativos_individualizados,
            'saldo_sem_patrimonio': (
                agregado['saldo'] - total_ativos_individualizados
            ),
        })

    estoque.sort(key=lambda item: (
        item['insumo'].categoria.nome,
        item['insumo'].descricao,
        item['base'].empresa.nome,
        item['base'].nome,
    ))


    # INDICADORES
    total_itens = len(estoque)
    criticos = sum(
        1
        for item in estoque
        if item['critico']
    )

    bases_com_saldo = len({
        item['base'].id
        for item in estoque
    })

    categorias_com_saldo = len({
        item['insumo'].categoria_id
        for item in estoque
    })


    # AGRUPAMENTO POR CATEGORIA
    estoque_por_categoria = defaultdict(list)

    for item in estoque:
        categoria_nome = item['insumo'].categoria.nome
        estoque_por_categoria[categoria_nome].append(item)

    return render(
        request,
        'insumos/estoque_insumos.html',
        {
            'estoque': estoque,
            'estoque_por_categoria': dict(
                estoque_por_categoria
            ),

            'total_itens': total_itens,
            'criticos': criticos,
            'ok_count': total_itens - criticos,
            'bases_com_saldo': bases_com_saldo,
            'categorias_com_saldo': categorias_com_saldo,

            # Opções completas dos filtros
            'empresas': empresas,
            'bases': bases_disponiveis,

            # Bases realmente consultadas
            'bases_consulta': bases_consulta,

            'exibir_filtros': exibir_filtros,
            'total_bases_disponiveis': total_bases_disponiveis,

            'filtro_empresa_id': empresa_id,
            'filtro_base_id': base_id,
            'aguardando_filtro_base': aguardando_filtro_base,
        },
    )


def _data_apos_meses(data_inicial, meses):
    indice_mes = data_inicial.month - 1 + meses
    ano = data_inicial.year + indice_mes // 12
    mes = indice_mes % 12 + 1
    dia = min(data_inicial.day, calendar.monthrange(ano, mes)[1])
    return data_inicial.replace(year=ano, month=mes, day=dia)


@login_required
@role_required('admin', 'gestor', 'operador')
@require_GET
def exportar_dados_epi(request):
    """Exporta dados operacionais de EPI sem incluir informações financeiras."""
    base_id = (request.GET.get('base') or '').strip()
    insumo_id = (request.GET.get('insumo') or '').strip()
    if not base_id.isdigit() or not insumo_id.isdigit():
        return HttpResponse('Informe uma Base e um EPI válidos.', status=400)
    base = get_object_or_404(
        Base.objects.select_related('empresa'),
        pk=base_id,
    )
    if not InsumosTenantPolicy.can_access_base(
        request.user,
        base,
        resource=InsumosTenantPolicy.SUPPLIES,
    ):
        raise PermissionDenied('Sem acesso a esta Base.')

    insumo = get_object_or_404(
        Insumo.objects.select_related('categoria'),
        pk=insumo_id,
        natureza=Insumo.Natureza.EPI,
    )
    filtros_validade = set(request.GET.getlist('validade'))
    filtros_registro = set(request.GET.getlist('registro'))
    permitidos_validade = {'vencido', 'proximo', 'vigente', 'sem_data'}
    permitidos_registro = {'ativo', 'inativo'}
    filtros_validade &= permitidos_validade
    filtros_registro &= permitidos_registro
    if not filtros_validade:
        filtros_validade = permitidos_validade
    if not filtros_registro:
        filtros_registro = permitidos_registro

    hoje = timezone.localdate()
    limite = _data_apos_meses(hoje, 6)
    lotes = LoteEpi.objects.filter(
        base=base,
        produto_epi__insumo=insumo,
    ).select_related('certificado', 'variante').annotate(
        quantidade_entradas=Sum(
            'movimentacoes__quantidade',
            filter=Q(movimentacoes__tipo__in=[
                'ENTRADA', 'DEVOLUCAO', 'AJUSTE_ENTRADA',
            ]),
        ),
        quantidade_saidas=Sum(
            'movimentacoes__quantidade',
            filter=Q(movimentacoes__tipo__in=[
                'SAIDA', 'PERDA', 'AJUSTE_SAIDA',
            ]),
        ),
    ).order_by(
        'ativo', 'certificado__validade_ca', 'validade_fisica', 'codigo_lote',
    )

    linhas = []
    for lote in lotes:
        certificado = lote.certificado
        datas = [
            valor for valor in (
                certificado.validade_ca if certificado else None,
                lote.validade_fisica,
            ) if valor
        ]
        if any(valor < hoje for valor in datas):
            status_validade = 'vencido'
            status_validade_label = 'Vencido'
        elif any(hoje <= valor <= limite for valor in datas):
            status_validade = 'proximo'
            status_validade_label = 'Próximo do vencimento (até 6 meses)'
        elif datas:
            status_validade = 'vigente'
            status_validade_label = 'Vigente por mais de 6 meses'
        else:
            status_validade = 'sem_data'
            status_validade_label = 'Sem data de validade'

        registro_ativo = bool(lote.ativo and (certificado is None or certificado.ativo))
        status_registro = 'ativo' if registro_ativo else 'inativo'
        if status_validade not in filtros_validade or status_registro not in filtros_registro:
            continue

        snapshot = certificado.snapshot_oficial if certificado else {}
        quantidade = max(
            (lote.quantidade_entradas or Decimal('0'))
            - (lote.quantidade_saidas or Decimal('0')),
            Decimal('0'),
        )
        _, situacao_ca = (
            _situacao_ca_para_exibicao(certificado)
            if certificado else ('atencao', 'Não consultada')
        )
        linhas.append([
            base.empresa.nome,
            base.nome,
            insumo.descricao,
            'Ativo' if registro_ativo else 'Inativo',
            status_validade_label,
            certificado.numero_ca if certificado else '',
            situacao_ca,
            certificado.validade_ca if certificado else None,
            snapshot.get('natureza', ''),
            snapshot.get('produto', ''),
            snapshot.get('marca', ''),
            snapshot.get('referencia', ''),
            snapshot.get('norma', ''),
            (lote.variante.tamanho or lote.variante.nome) if lote.variante else '',
            quantidade,
            lote.codigo_lote,
            lote.fabricado_em,
            lote.validade_fisica,
            lote.observacao,
        ])

    workbook = openpyxl.Workbook()
    planilha = workbook.active
    planilha.title = 'EPIs'
    planilha.append([
        'EMPRESA', 'BASE', 'INSUMO', 'STATUS DO REGISTRO', 'STATUS DA VALIDADE',
        'CA', 'SITUAÇÃO OFICIAL DO CA', 'VALIDADE DO CA',
        'NATUREZA DA FABRICAÇÃO', 'EQUIPAMENTO OFICIAL', 'MARCA', 'REFERÊNCIA',
        'NORMA', 'TAMANHO', 'QUANTIDADE', 'LOTE', 'FABRICAÇÃO',
        'VALIDADE FÍSICA', 'OBSERVAÇÃO',
    ])
    for linha in linhas:
        planilha.append(linha)
    planilha.freeze_panes = 'A2'
    planilha.auto_filter.ref = planilha.dimensions
    for celula in planilha[1]:
        celula.font = openpyxl.styles.Font(bold=True, color='FFFFFF')
        celula.fill = openpyxl.styles.PatternFill('solid', fgColor='1F3F77')
    for coluna in planilha.columns:
        largura = min(max(len(str(celula.value or '')) for celula in coluna) + 2, 55)
        planilha.column_dimensions[coluna[0].column_letter].width = largura
    for linha in planilha.iter_rows(min_row=2):
        for indice in (7, 16, 17):
            linha[indice].number_format = 'DD/MM/YYYY'

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    nome_seguro = ''.join(
        caractere if caractere.isalnum() else '_'
        for caractere in insumo.descricao.lower()
    ).strip('_') or 'epi'
    response['Content-Disposition'] = (
        f'attachment; filename="epi_{nome_seguro}_{hoje.isoformat()}.xlsx"'
    )
    workbook.save(response)
    return response

@login_required
def kpi_inventarios(request):

    qs = InsumosTenantPolicy.inventories(
        request.user, Inventario.objects.all()
    )

    data = {
        "planejados": qs.filter(status="PLANEJADO").count(),
        "andamento": qs.filter(status="EM_ANDAMENTO").count(),
        "finalizados": qs.filter(status="FINALIZADO").count(),
    }

    return JsonResponse(data)

@login_required
def consumo_por_base(request):

    data = (
        InsumosTenantPolicy.consumptions(
            request.user, ConsumoInsumo.objects.all()
        )
        .values("inventario__base__nome")
        .annotate(total=Sum("valor_total"))
        .order_by("-total")
    )

    return JsonResponse(list(data), safe=False)

@login_required
def ranking_insumos(request):

    data = (
        InsumosTenantPolicy.consumptions(
            request.user, ConsumoInsumo.objects.all()
        )
        .values("insumo__descricao")
        .annotate(total=Sum("quantidade"))
        .order_by("-total")[:10]
    )

    return JsonResponse(list(data), safe=False)

@login_required
def consumo_por_mes(request):

    data = (
        InsumosTenantPolicy.consumptions(
            request.user, ConsumoInsumo.objects.all()
        )
        .annotate(mes=TruncMonth("criado_em"))
        .values("mes")
        .annotate(total=Sum("valor_total"))
        .order_by("mes")
    )

    return JsonResponse(list(data), safe=False)

@login_required
def lista_insumos(request):

    insumos = Insumo.objects.select_related('categoria').order_by(
        'categoria__nome',
        'descricao'
    )

    categoria = request.GET.get('categoria')

    if categoria:
        insumos = insumos.filter(categoria_id=categoria)

    return render(request, 'insumos/lista_insumos.html', {
        'insumos': insumos
    })

@login_required
def criar_item_insumo(request):
    if not ComprasAccessPolicy.pode_gerenciar_catalogo(request.user):
        raise PermissionDenied('Sem permissao para cadastrar insumos.')

    item_nfe_origem = None
    aquisicao_id = request.GET.get('aquisicao', '').strip()
    item_nfe_id = request.GET.get('item_nfe', '').strip()
    if aquisicao_id or item_nfe_id:
        if not aquisicao_id.isdigit() or not item_nfe_id.isdigit():
            raise PermissionDenied('Referência de NF-e inválida.')
        from compras.models import ItemNotaFiscalAquisicao
        from compras.policies import AquisicaoAccessPolicy

        item_nfe_origem = get_object_or_404(
            ItemNotaFiscalAquisicao.objects.select_related(
                'nota_fiscal__aquisicao__empresa',
                'nota_fiscal__aquisicao__base_destino',
            ).filter(
                nota_fiscal__aquisicao__in=AquisicaoAccessPolicy.documentos(
                    request.user,
                ),
            ),
            pk=item_nfe_id,
            nota_fiscal__aquisicao_id=aquisicao_id,
        )

    base_inicial = None
    base_id = (
        str(item_nfe_origem.nota_fiscal.aquisicao.base_destino_id or '')
        if item_nfe_origem is not None
        else request.GET.get('base', '').strip()
    )
    if base_id.isdigit():
        base_inicial = InsumosTenantPolicy.bases(
            request.user,
            resource=InsumosTenantPolicy.SUPPLIES,
            action=InsumosTenantPolicy.EDIT,
        ).filter(pk=base_id).select_related('empresa').first()
    initial = {'base_lote': base_inicial} if base_inicial else {}
    if item_nfe_origem is not None:
        initial.update({
            'descricao': item_nfe_origem.descricao,
            'termo_pesquisa_online': item_nfe_origem.descricao,
            'unidade_medida': item_nfe_origem.unidade or 'UN',
            'ativo': True,
        })
    form = InsumoForm(
        request.POST or None,
        request.FILES or None,
        user=request.user,
        initial=initial or None,
    )
    if item_nfe_origem is not None:
        empresa_origem = item_nfe_origem.nota_fiscal.aquisicao.empresa
        form.fields['base_lote'].queryset = form.fields['base_lote'].queryset.filter(
            empresa=empresa_origem,
        )
        form.fields['base_lote'].required = True
        form.fields['base_lote'].help_text = (
            'Selecione a Base desta empresa. O insumo só será criado após salvar.'
        )
        if base_inicial:
            form.fields['base_lote'].initial = base_inicial.pk
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            insumo = form.save()
            base_catalogo = form.cleaned_data.get('base_lote') or base_inicial
            if base_catalogo:
                from compras.models import CodigoCatalogo

                codigo = CodigoCatalogo.objects.filter(
                    empresa=base_catalogo.empresa,
                    insumo=insumo,
                ).order_by('-ativo', 'pk').first()
                if codigo:
                    if not codigo.ativo:
                        codigo.ativo = True
                        codigo.save(update_fields=['ativo', 'atualizado_em'])
                else:
                    CodigoCatalogo.objects.create(
                        empresa=base_catalogo.empresa,
                        insumo=insumo,
                        tipo=CodigoCatalogo.Tipo.INTERNO,
                        codigo=f'INS-{base_catalogo.empresa_id}-{insumo.pk}',
                        criado_por=request.user,
                    )

            if item_nfe_origem is not None:
                if not base_catalogo:
                    raise ValidationError('Selecione a Base para vincular o insumo à empresa.')
                from compras.nfe import CatalogoNFeService

                CatalogoNFeService.confirmar_cadastro_assistido(
                    item=item_nfe_origem,
                    usuario=request.user,
                    insumo=insumo,
                    empresa=base_catalogo.empresa,
                )

            solicitacao_id = request.GET.get('solicitacao', '').strip()
            item_id = request.GET.get('item', '').strip()
            if solicitacao_id.isdigit() and item_id.isdigit():
                from insumos.models import ItemSolicitacaoInsumo
                from insumos.services.solicitacao_service import SolicitacaoService

                item = ItemSolicitacaoInsumo.objects.select_related(
                    'solicitacao__base__empresa',
                ).filter(
                    pk=item_id,
                    solicitacao_id=solicitacao_id,
                    tipo=ItemSolicitacaoInsumo.Tipo.NOVO_ITEM,
                ).first()
                solicitacao_visivel = InsumosTenantPolicy.requests(
                    request.user,
                    SolicitacaoInsumo.objects.all(),
                    action=InsumosTenantPolicy.APPROVE,
                ).filter(pk=solicitacao_id).exists()
                if (
                    not item or not solicitacao_visivel or not base_catalogo
                    or item.solicitacao.base_id != base_catalogo.pk
                ):
                    raise PermissionDenied(
                        'A solicitação não pertence à Base selecionada.'
                    )
                SolicitacaoService.resolver_novo_item(
                    item=item,
                    usuario=request.user,
                    insumo=insumo,
                    observacao='Item autorizado e criado a partir da solicitação.',
                )
        messages.success(request, 'Insumo cadastrado com sucesso.')
        if item_nfe_origem is not None:
            return redirect(
                'compras:aquisicao_detalhe',
                pk=item_nfe_origem.nota_fiscal.aquisicao_id,
            )
        if request.GET.get('solicitacao', '').isdigit():
            return redirect(
                'insumos:detalhe_solicitacao',
                pk=request.GET['solicitacao'],
            )
        return redirect('insumos:editar_insumos', pk=insumo.pk)

    return render(request, 'insumos/criar_insumo.html', {
        'form': form,
        'item_nfe_origem': item_nfe_origem,
    })


@login_required
def cadastrar_insumo(request):
    if not ComprasAccessPolicy.pode_gerenciar_catalogo(request.user):
        raise PermissionDenied('Sem permissao para registrar entradas de insumos.')

    if request.method == 'POST':

        form = CadastroInsumoForm(request.POST, user=request.user)

        if form.is_valid():
            with transaction.atomic():
                base = form.cleaned_data['base']
                insumo = form.cleaned_data['insumo']
                quantidade = form.cleaned_data['quantidade']
                lote_epi, ativo_individualizado = form.criar_vinculos_da_entrada()

                MovimentacaoService.entrada(
                    base=base,
                    insumo=insumo,
                    quantidade=quantidade,
                    usuario=request.user,
                    valor_unitario=Decimal('0.00'),
                    observacao='Cadastro inicial de estoque',
                    lote_epi=lote_epi,
                    ativo_individualizado=ativo_individualizado,
                )

            messages.success(request, 'Entrada registrada com sucesso.')

            return redirect('insumos:cadastrar_insumos')

    else:

        form = CadastroInsumoForm(user=request.user)

    return render(request, 'insumos/cadastrar_insumos.html', {'form': form})

@login_required
def get_equipamentos_disponiveis(request, categoria):
    equipamentos = ChecklistCatalogService.equipment(secure_queryset(
        Equipamento.objects.filter(
            status='ATIVO', finalidade=Equipamento.Finalidade.OPERACIONAL,
            produto__categoria__iexact=categoria,
        ),
        request.user,
        resource=InsumosTenantPolicy.CHECKLISTS,
    ))

    data = [{
        'id': eq.id,
        'text': f"{eq.numero_serie} - {eq.produto.descricao} - {eq.patrimonio}",
        'numero_serie': eq.numero_serie,
        'patrimonio': eq.patrimonio
    } for eq in equipamentos]

    return JsonResponse({'results': data})

@login_required
def get_lotes_tags_disponiveis(request):
    lotes = InsumosTenantPolicy.lots(
        request.user,
        LoteTag.objects.filter(ativo=True, quantidade_disponivel__gt=0),
    )

    data = [{
        'id': lote.id,
        'text': f"{lote.base.nome} - Lote {lote.numero_inicial} a {lote.numero_final} (Disponíveis: {lote.quantidade_disponivel})",
        'numero_inicial': lote.numero_inicial,
        'numero_final': lote.numero_final,
        'quantidade_disponivel': lote.quantidade_disponivel
    } for lote in lotes]

    return JsonResponse({'results': data})

@login_required
def editar_insumo(request, pk):
    if not ComprasAccessPolicy.pode_gerenciar_catalogo(request.user):
        raise PermissionDenied('Sem permissao para editar insumos.')

    insumo = get_object_or_404(Insumo, pk=pk)

    if request.method == 'POST':
        form = InsumoForm(request.POST, request.FILES, instance=insumo, user=request.user)

        if form.is_valid():
            with transaction.atomic():
                form.save()
            messages.success(request, 'Insumo atualizado com sucesso.')
            return redirect('insumos:lista_insumos')

    else:
        form = InsumoForm(instance=insumo, user=request.user)

    produto_epi = getattr(insumo, 'dados_epi', None)
    lotes_epi = (
        InsumosTenantPolicy.epi_lots(
            request.user,
            produto_epi.lotes.select_related('base', 'variante', 'certificado'),
        )
        if produto_epi
        else LoteEpi.objects.none()
    )
    ativos_individualizados = InsumosTenantPolicy.individualized_assets(
        request.user,
        insumo.ativos_individualizados.select_related('base', 'base__empresa'),
    )
    return render(request, 'insumos/editar_insumos.html',
        {
            'form': form,
            'insumo': insumo,
            'produto_epi': produto_epi,
            'lotes_epi': lotes_epi,
            'ativos_individualizados': ativos_individualizados,
        }
    )

@login_required
def insumos_por_categoria(request):

    categoria_id = request.GET.get('categoria')

    if not categoria_id:
        return JsonResponse({'insumos': []})

    insumos = Insumo.objects.filter(
        categoria_id=categoria_id,
        ativo=True,
    ).select_related('categoria').order_by('descricao')

    return JsonResponse({
        'insumos': [
            {
                'id': insumo.id,
                'descricao': insumo.descricao,
                'natureza': insumo.natureza,
                'forma_controle': insumo.forma_controle,
                'epi': insumo.natureza == Insumo.Natureza.EPI,
                'bota': 'BOTA' in (insumo.descricao or '').upper(),
                'permite_patrimonio': (
                    (insumo.categoria.nome or '').strip().upper() == 'OPERACIONAL'
                    or insumo.natureza == Insumo.Natureza.REUTILIZAVEL
                    or insumo.forma_controle == Insumo.FormaControle.INDIVIDUALIZADO
                ),
            }
            for insumo in insumos
        ],
    })

def finalizar_checklist_legado(checklist_id, usuario):
    checklist = ChecklistDiario.objects.get(id=checklist_id)

    with transaction.atomic():
        ChecklistService.finalizar(checklist=checklist, usuario=usuario)

def checklist_list(request):
    checklists = ChecklistDiario.objects.all()
    return render(request, 'insumos/checklist_list.html', {'checklists': checklists})

def serializar_valor(valor):
    """Converte objetos time, datetime, date para string serializável."""
    if isinstance(valor, time):
        return valor.strftime('%H:%M:%S')
    elif isinstance(valor, (datetime, date)):
        return valor.isoformat()
    elif isinstance(valor, Decimal):
        return float(valor)
    return valor

def normalizar_nome_base(valor):
    valor = unicodedata.normalize('NFKD', str(valor or ''))
    valor = ''.join(ch for ch in valor if not unicodedata.combining(ch))
    return ' '.join(valor.upper().split())

def regional_termina_com_x(valor):
    partes = normalizar_nome_base(valor).split()
    return bool(partes and partes[-1] == 'X')

def normalizar_cabecalho_excel(valor):
    valor = normalizar_nome_base(valor)
    return valor.replace('º', '').replace('°', '')

def encontrar_linha_cabecalho_calendario(sheet):
    max_linhas = min(sheet.max_row, 30)
    for row_idx, row in enumerate(sheet.iter_rows(min_row=1, max_row=max_linhas, values_only=True), start=1):
        valores = [normalizar_cabecalho_excel(valor) for valor in row if valor is not None]
        if (
            'SIGLA' in valores and
            'DATA' in valores and
            'REGIONAL' in valores and
            any('LOJA' in valor for valor in valores)
        ):
            return row_idx

    return None

def resolver_nome_base_importada(regional_nome, regional_map, empresa_oxxo=None):
    nome_base = regional_map.get(regional_nome)
    if nome_base is None:
        regional_normalizado = normalizar_nome_base(regional_nome)
        mapa_normalizado = {
            normalizar_nome_base(chave): valor
            for chave, valor in regional_map.items()
        }
        nome_base = mapa_normalizado.get(regional_normalizado, regional_nome)

    nome_normalizado = normalizar_nome_base(nome_base)
    if not nome_normalizado or nome_normalizado == 'TODAS':
        return None

    if regional_termina_com_x(nome_base) and not normalizar_nome_base(nome_base).startswith('OXXO '):
        nome_oxxo = f'OXXO {str(nome_base).strip()}'
        nome_oxxo_normalizado = normalizar_nome_base(nome_oxxo)

        base_existente = next(
            (
                base
                for base in Base.objects.filter(empresa=empresa_oxxo)
                if normalizar_nome_base(base.nome) == nome_oxxo_normalizado
            ),
            None
        ) if empresa_oxxo is not None else None
        return base_existente.nome if base_existente else nome_oxxo

    if nome_normalizado in {'RJ', 'RIO DE JANEIRO'}:
        return 'RIO DE JANEIRO'

    if nome_normalizado.startswith('SP INT '):
        return nome_base

    if nome_normalizado.startswith('SP '):
        return 'SÃO PAULO'

    if 'CURITIBA' in nome_normalizado or 'FLORIPA' in nome_normalizado:
        return 'PR CURITIBA'

    return nome_base

def obter_base_importada(
    regional_nome,
    regional_map,
    empresa_padrao,
    empresa_oxxo=None,
):
    nome_base = resolver_nome_base_importada(
        regional_nome,
        regional_map,
        empresa_oxxo,
    )
    if nome_base is None:
        return None

    empresa_base = empresa_para_base_importada(
        nome_base,
        empresa_padrao,
        empresa_oxxo,
    )
    nome_normalizado = normalizar_nome_base(nome_base)
    return next(
        (
            base
            for base in Base.objects.filter(empresa=empresa_base)
            if normalizar_nome_base(base.nome) == nome_normalizado
        ),
        None,
    )

def empresa_para_base_importada(nome_base, empresa_padrao, empresa_oxxo=None):
    nome_normalizado = normalizar_nome_base(nome_base)
    if (
        empresa_oxxo is not None
        and (
            nome_normalizado.startswith('OXXO ')
            or regional_termina_com_x(nome_base)
        )
    ):
        return empresa_oxxo

    return empresa_padrao

def texto_excel(valor):
    if valor is None:
        return ''
    if isinstance(valor, float) and valor.is_integer():
        return str(int(valor))
    return str(valor).strip()

def inteiro_excel(valor):
    texto = texto_excel(valor)
    if not texto:
        return None
    try:
        return int(float(texto.replace(',', '.')))
    except (TypeError, ValueError):
        return None

def data_excel_para_date(valor):
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor

    texto = texto_excel(valor)
    if not texto:
        return None

    data_parseada = parse_date(texto[:10])
    if data_parseada:
        return data_parseada

    for formato in ('%d/%m/%Y', '%d/%m/%y'):
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue

    return None

def adicionar_aviso_importacao(resumo, mensagem, limite=50):
    resumo['avisos_total'] = resumo.get('avisos_total', 0) + 1
    if len(resumo['avisos']) < limite:
        resumo['avisos'].append(mensagem)

def importar_alteracoes_calendario(
    wb,
    arquivo_nome,
    usuario,
    regional_map,
    empresa_padrao,
    empresa_oxxo,
    resumo,
):
    abas_alteracoes = [
        nome
        for nome in wb.sheetnames
        if normalizar_nome_base(nome) == 'ALTERACOES'
    ]
    if not abas_alteracoes:
        return 0

    total = 0
    blocos = [
        ('ATUAL', range(2, 10)),
        ('HISTORICO', range(11, 19)),
    ]

    for aba_nome in abas_alteracoes:
        sheet = wb[aba_nome]
        for origem_bloco, colunas in blocos:
            for row_idx in range(3, sheet.max_row + 1):
                valores = [sheet.cell(row=row_idx, column=col).value for col in colunas]
                if not any(valores):
                    continue

                revisao, data_valor, cliente_sigla, loja, descricao, regional_nome, solicitante, observacao = valores
                cliente_sigla = texto_excel(cliente_sigla)
                loja = texto_excel(loja)
                descricao = texto_excel(descricao)
                regional_nome = texto_excel(regional_nome)

                if not any([cliente_sigla, loja, descricao, regional_nome]):
                    continue

                data_alteracao = data_excel_para_date(data_valor)
                cliente = Cliente.objects.filter(sigla=cliente_sigla).first() if cliente_sigla else None
                base = None

                if regional_nome:
                    base = obter_base_importada(
                        regional_nome,
                        regional_map,
                        empresa_padrao,
                        empresa_oxxo,
                    )
                    if base is None and normalizar_nome_base(regional_nome) != 'TODAS':
                        adicionar_aviso_importacao(
                            resumo,
                            f'Aba Alteracoes, linha {row_idx}: regional '
                            f'{regional_nome} não corresponde a uma base cadastrada.'
                        )

                AlteracaoCalendario.objects.update_or_create(
                    origem_bloco=origem_bloco,
                    revisao=inteiro_excel(revisao),
                    data=data_alteracao,
                    cliente_sigla=cliente_sigla,
                    loja=loja,
                    descricao=descricao,
                    regional_nome=regional_nome,
                    defaults={
                        'cliente': cliente,
                        'base': base,
                        'solicitante': texto_excel(solicitante),
                        'observacao': texto_excel(observacao),
                        'arquivo': arquivo_nome,
                        'importado_por': usuario,
                    }
                )
                total += 1

                if not cliente and cliente_sigla:
                    adicionar_aviso_importacao(
                        resumo,
                        f'Aba Alteracoes, linha {row_idx}: cliente {cliente_sigla} nao encontrado.'
                    )

    return total

@staff_member_required
def importar_excel(request):
    if not request.user.is_superuser:
        raise PermissionDenied('A importação global é exclusiva do superuser.')
    execution_scope = IntegrationExecutionScope.platform_global(
        'CALENDARIO_INVENTARIOS_XLSX'
    )
    empresas_importacao = Empresa.objects.filter(ativa=True).order_by('nome')
    if request.method == 'POST' and request.FILES.get('arquivo'):
        empresa_padrao = empresas_importacao.filter(
            pk=request.POST.get('empresa_padrao'),
        ).first()
        if empresa_padrao is None:
            messages.error(request, 'Selecione a empresa principal da importação.')
            return redirect('insumos:importar_excel')
        empresa_oxxo = None
        empresa_oxxo_id = request.POST.get('empresa_oxxo')
        if empresa_oxxo_id:
            empresa_oxxo = empresas_importacao.filter(pk=empresa_oxxo_id).first()
            if empresa_oxxo is None:
                messages.error(request, 'A empresa alternativa informada não está ativa.')
                return redirect('insumos:importar_excel')

        arquivo = request.FILES['arquivo']
        try:
            wb = openpyxl.load_workbook(arquivo, data_only=True)
        except Exception as e:
            messages.error(request, f'Erro ao ler o arquivo: {e}')
            return redirect('insumos:importar_excel')

        REGIONAL_MAP = {
            'PORTO ALEGRE': 'PORTO ALEGRE',
            'PR CURITIBA': 'PR CURITIBA',
            'PR MARINGÁ': 'PR MARINGÁ',
            'PR LONDRINA': 'PR LONDRINA',
            'PR PARANAGUÁ': 'PR PARANAGUÁ',
            'SC FLORIPA': 'SC FLORIPA',
            'SP INT CPN': 'SP INT CPN',
            'SP INT LIMEIRA': 'SP INT LIMEIRA',
            'SP INT BAURU': 'SP INT BAURU',
            'SP INT RIBEIRÃO': 'SP INT RIBEIRÃO',
            'SP INT STA ISA': 'SP INT STA ISABEL',
            'SP LESTE ITAQUA': 'SP LESTE ITAQUA',
            'SP LESTE': 'SÃO PAULO',
            'SP SUL': 'SÃO PAULO',
            'RJ': 'RIO DE JANEIRO',
            'SP LESTE X': 'OXXO SP LESTE X',
            'SP SUL X': 'OXXO SP SUL X',
            'SP LITORAL X': 'OXXO SP LITORAL X',
            'SP INT CPN X': 'OXXO SP INT CPN X',
            'SP INT JUNDIAÍ X': 'OXXO SP INT JUNDIAI X',
            'SP INT PIRACICABA X': 'OXXO SP INT PIRACICABA X',
            'SP INT SOROCABA X': 'OXXO SP INT SOROCABA X',
            'SP INT VALE X': 'OXXO SP INT VALE X',
            'SP LESTE GRU X': 'OXXO SP LESTE GRU X',
            'SP LESTE AND X': 'OXXO SP LESTE AND X',
        }

        # Mapeamento das colunas do Excel para os campos do modelo
        COLUMN_MAP = {
            'TIPO': 'tipo',
            'PESSOAS': 'pessoas',
            'OBSERVAÇÃO': 'observacao',
            'LÍDER': 'lider',
            'PONTO DE ENCONTRO': 'ponto_encontro',
            'HORÁRIO DO PONTO DE ENCONTRO': 'horario_ponto',
            'HORÁRIO DE INÍCIO': 'horario_inicio',
            'TIPO DA VISITA': 'tipo_visita',
            'RESPONSÁVEL PELA VISITA': 'responsavel_visita',
            'DATA DA VISITA': 'data_visita',
            'HORÁRIO DA VISITA': 'horario_visita',
            'RELATÓRIO DE VISITA': 'relatorio_visita',
            'PREP': 'prep',
            'HISTÓRICO EQUIPE': 'historico_equipe',
            'HISTÓRICO PEÇAS': 'historico_pecas',
            'HISTÓRICO SATISFAÇÃO': 'historico_satisfacao',
            'HISTÓRICO PREPARAÇÃO': 'historico_preparacao',
            'HISTÓRICO LÍDER': 'historico_lider',
            'HISTÓRICO DATA': 'historico_data',
            'EQUIPE PLAN': 'equipe_plan',
            'PREVISÃO DE PEÇAS': 'previsao_pecas',
            'PROD MÉDIA': 'prod_media',
            'BID': 'bid',
            'CNPJ': 'cnpj',
            'CEP': 'cep',
            'ENVIO DA ESCALA': 'envio_escala',
            'CHAVE': 'chave',
        }

        resumo_importacao = {
            'arquivo': arquivo.name,
            'escopo': execution_scope.kind,
            'empresa_padrao': empresa_padrao.nome,
            'empresa_oxxo': empresa_oxxo.nome if empresa_oxxo else '',
            'clientes': 0,
            'alteracoes': 0,
            'inventarios_criados': 0,
            'inventarios_atualizados': 0,
            'bases_criadas': 0,
            'removidos': 0,
            'preservados_monitoramento': 0,
            'pendencias_monitoramento_reprocessadas': 0,
            'pendencias_monitoramento_aplicadas': 0,
            'abas': [],
            'avisos': [],
            'avisos_total': 0,
        }

        abas_calendario = [
            (nome, encontrar_linha_cabecalho_calendario(wb[nome]))
            for nome in wb.sheetnames
        ]
        abas_calendario = [
            (nome, linha)
            for nome, linha in abas_calendario
            if linha
        ]

        with transaction.atomic():
            # 1. Processar aba "Siglas e Tipos" → Clientes
            if 'Siglas e Tipos' in wb.sheetnames:
                sheet = wb['Siglas e Tipos']
                clientes_processados = 0
                for row in sheet.iter_rows(min_row=2, values_only=True):
                    sigla, nome, segmento, status = row[0], row[1], row[2], row[3]
                    if sigla and nome:
                        status_relatorio = str(status or '').strip().upper()
                        Cliente.objects.update_or_create(
                            sigla=sigla,
                            defaults={
                                'nome': nome,
                                'ativo': status_relatorio in {'ATIVO', 'LATAM'},
                                'status_relatorio': status_relatorio,
                            }
                        )
                        clientes_processados += 1
                resumo_importacao['clientes'] = clientes_processados

            resumo_importacao['alteracoes'] = importar_alteracoes_calendario(
                wb,
                arquivo.name,
                request.user,
                REGIONAL_MAP,
                empresa_padrao,
                empresa_oxxo,
                resumo_importacao,
            )

            # 2. Processar abas de inventário
            if not abas_calendario:
                adicionar_aviso_importacao(resumo_importacao, 'Nenhuma aba de inventario encontrada.')
                request.session['resumo_importacao_excel'] = resumo_importacao
                messages.warning(request, 'Importacao finalizada sem abas de inventario. Confira o resumo abaixo.')
                return redirect('insumos:importar_excel')

            inventarios_importados_ids = set()
            escopos_importados = set()
            monitoramento_chaves_afetadas = set()

            for aba_nome, cabecalho in abas_calendario:
                sheet = wb[aba_nome]

                # Encontrar linha de cabeçalho (SIGLA na coluna B)
                cabecalho = None
                for row_idx, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                    if row and len(row) > 1 and row[1] == 'SIGLA':
                        cabecalho = row_idx
                        break

                if not encontrar_linha_cabecalho_calendario(sheet):
                    adicionar_aviso_importacao(resumo_importacao, f'Cabecalho nao encontrado na aba "{aba_nome}".')
                    continue

                cabecalho = encontrar_linha_cabecalho_calendario(sheet)
                header_row = list(sheet.iter_rows(min_row=cabecalho, max_row=cabecalho, values_only=True))[0]

                # Mapear índices das colunas obrigatórias
                col_map = {}
                for idx, col_name in enumerate(header_row):
                    if col_name == 'SIGLA':
                        col_map['sigla'] = idx
                    elif col_name == 'Nº DA LOJA':
                        col_map['loja'] = idx
                    elif col_name == 'DATA':
                        col_map['data'] = idx
                    elif col_name == 'ENDEREÇO':
                        col_map['endereco'] = idx
                    elif col_name == 'BAIRRO/NOME DA LOJA':
                        col_map['bairro'] = idx
                    elif col_name == 'CIDADE':
                        col_map['cidade'] = idx
                    elif col_name == 'REGIONAL':
                        col_map['regional'] = idx

                for idx, col_name in enumerate(header_row):
                    col_name_normalizado = normalizar_cabecalho_excel(col_name)
                    if col_name_normalizado == 'SIGLA':
                        col_map['sigla'] = idx
                    elif 'LOJA' in col_name_normalizado and 'BAIRRO' not in col_name_normalizado:
                        col_map['loja'] = idx
                    elif col_name_normalizado == 'DATA':
                        col_map['data'] = idx
                    elif col_name_normalizado == 'ENDERECO':
                        col_map['endereco'] = idx
                    elif 'BAIRRO' in col_name_normalizado:
                        col_map['bairro'] = idx
                    elif col_name_normalizado == 'CIDADE':
                        col_map['cidade'] = idx
                    elif col_name_normalizado == 'REGIONAL':
                        col_map['regional'] = idx

                colunas_obrigatorias = ['sigla', 'loja', 'data', 'regional']
                if not all(key in col_map for key in colunas_obrigatorias):
                    adicionar_aviso_importacao(resumo_importacao, f'Aba "{aba_nome}" nao possui colunas obrigatorias.')
                    continue

                contador = 0
                atualizados = 0
                for row_idx, row in enumerate(
                    sheet.iter_rows(min_row=cabecalho + 1, values_only=True),
                    start=cabecalho + 1,
                ):
                    if not row or not any(row):
                        continue

                    # --- Capturar campos obrigatórios ---
                    sigla = row[col_map['sigla']] if col_map.get('sigla') is not None and len(row) > col_map[
                        'sigla'] else None
                    loja = row[col_map['loja']] if col_map.get('loja') is not None and len(row) > col_map[
                        'loja'] else None
                    data_str = row[col_map['data']] if col_map.get('data') is not None and len(row) > col_map[
                        'data'] else None
                    endereco = row[col_map['endereco']] if col_map.get('endereco') is not None and len(row) > col_map[
                        'endereco'] else ''
                    bairro = row[col_map['bairro']] if col_map.get('bairro') is not None and len(row) > col_map[
                        'bairro'] else ''
                    cidade = row[col_map['cidade']] if col_map.get('cidade') is not None and len(row) > col_map[
                        'cidade'] else ''
                    regional_nome = row[col_map['regional']] if col_map.get('regional') is not None and len(row) > \
                                                                col_map['regional'] else None

                    if not sigla or not loja or not data_str or not regional_nome:
                        continue

                    # --- Capturar TODAS as colunas (incluindo as extras) ---
                    dados_completos = {}
                    for idx, valor in enumerate(row):
                        if idx < len(header_row):
                            nome_coluna = header_row[idx]
                        else:
                            nome_coluna = f"col_{idx}"
                        if valor is not None:
                            dados_completos[nome_coluna] = serializar_valor(valor)

                    # Remover colunas que já foram extraídas (para não duplicar)
                    colunas_extraidas = ['SIGLA', 'Nº DA LOJA', 'DATA', 'ENDEREÇO', 'BAIRRO/NOME DA LOJA', 'CIDADE',
                                         'REGIONAL']
                    for col in colunas_extraidas:
                        dados_completos.pop(col, None)

                    dados_completos['_importacao_calendario'] = {
                        'arquivo': arquivo.name,
                        'aba': aba_nome,
                        'linha': row_idx,
                        'regional_excel': regional_nome,
                        'importado_em': timezone.now().isoformat(),
                    }

                    # --- Buscar cliente ---
                    try:
                        cliente = Cliente.objects.get(sigla=sigla)
                    except Cliente.DoesNotExist:
                        adicionar_aviso_importacao(
                            resumo_importacao,
                            f'Aba {aba_nome}, linha {row_idx}: cliente {sigla} nao encontrado.'
                        )
                        continue

                    # --- Mapear regional ---
                    base = obter_base_importada(
                        regional_nome,
                        REGIONAL_MAP,
                        empresa_padrao,
                        empresa_oxxo,
                    )
                    if base is None:
                        adicionar_aviso_importacao(
                            resumo_importacao,
                            f'Aba {aba_nome}, linha {row_idx}: regional '
                            f'{regional_nome} não corresponde a uma base cadastrada.'
                        )
                        continue

                    # --- Converter data ---
                    if isinstance(data_str, datetime):
                        data_inicio = data_str.date()
                    else:
                        data_inicio = parse_date(str(data_str)) if data_str else None
                    if not data_inicio:
                        adicionar_aviso_importacao(
                            resumo_importacao,
                            f'Aba {aba_nome}, linha {row_idx}: data invalida para {sigla} loja {loja}.'
                        )
                        continue

                    # --- Preparar defaults com campos extras ---
                    defaults = {
                        'status': 'PLANEJADO',
                        'criado_por': request.user,
                        'endereco': endereco,
                        'bairro': bairro,
                        'cidade': cidade,
                        'dados_brutos': dados_completos,
                    }

                    # --- Mapear colunas extras para os campos do modelo ---
                    for excel_col, model_field in COLUMN_MAP.items():
                        valor = dados_completos.get(excel_col)
                        if valor is not None and str(valor).strip():
                            # Conversão de tipos
                            if model_field in ['pessoas', 'equipe_plan', 'previsao_pecas']:
                                try:
                                    valor = int(float(valor))
                                except (ValueError, TypeError):
                                    valor = None
                            elif model_field in ['prep', 'prod_media']:
                                try:
                                    valor = float(valor)
                                except (ValueError, TypeError):
                                    valor = None
                            elif model_field in ['horario_ponto', 'horario_inicio', 'horario_visita']:
                                if isinstance(valor, time):
                                    pass  # já é time
                                else:
                                    try:
                                        if isinstance(valor, str) and ':' in valor:
                                            valor = datetime.strptime(valor, '%H:%M:%S').time()
                                        else:
                                            valor = None
                                    except:
                                        valor = None
                            elif model_field in ['data_visita', 'historico_data', 'envio_escala']:
                                if isinstance(valor, datetime):
                                    valor = valor.date()
                                else:
                                    try:
                                        valor = parse_date(str(valor))
                                    except:
                                        valor = None
                            defaults[model_field] = valor

                    # O tipo faz parte da identidade: uma loja pode ter CA, CP e T no mesmo dia.
                    tipo_inventario = defaults.get('tipo') or ''
                    loja_normalizada = (
                        str(int(loja))
                        if isinstance(loja, float) and loja.is_integer()
                        else str(loja).strip()
                    )
                    if cliente.sigla == 'OXX' and tipo_inventario == 'T':
                        candidatos_identidade = Inventario.objects.filter(
                            cliente=cliente,
                            loja=loja_normalizada,
                            base__empresa_id=base.empresa_id,
                            data_inicio=data_inicio,
                            tipo=tipo_inventario,
                        ).order_by('pk')
                        quantidade_candidatos = candidatos_identidade.count()
                        if quantidade_candidatos > 1:
                            ids_ambiguos = set(
                                candidatos_identidade.values_list('pk', flat=True)
                            )
                            inventarios_importados_ids.update(ids_ambiguos)
                            escopos_importados.add((
                                data_inicio.year, data_inicio.month, base.id,
                            ))
                            adicionar_aviso_importacao(
                                resumo_importacao,
                                f'Aba {aba_nome}, linha {row_idx}: há mais de um '
                                f'inventário OXX T para a loja {loja_normalizada} '
                                f'na data {data_inicio:%d/%m/%Y}; vínculo automático suspenso.'
                            )
                            monitoramento_chaves_afetadas.add((
                                base.empresa_id, loja_normalizada, data_inicio,
                            ))
                            continue
                        inventario = candidatos_identidade.first()
                        created = inventario is None
                        if created:
                            valores_criacao = dict(defaults)
                            valores_criacao.pop('tipo', None)
                            inventario = Inventario.objects.create(
                                cliente=cliente,
                                loja=loja_normalizada,
                                base=base,
                                data_inicio=data_inicio,
                                tipo=tipo_inventario,
                                **valores_criacao,
                            )
                    else:
                        inventario, created = Inventario.objects.get_or_create(
                            cliente=cliente,
                            loja=loja_normalizada,
                            base=base,
                            data_inicio=data_inicio,
                            tipo=tipo_inventario,
                            defaults=defaults,
                        )
                    if not created:
                        from integracao.models import InventoryPlanningEventBinding
                        sincronizado_api = InventoryPlanningEventBinding.objects.filter(
                            inventory=inventario
                        ).exists()
                        if sincronizado_api:
                            adicionar_aviso_importacao(
                                resumo_importacao,
                                f'Aba {aba_nome}, linha {row_idx}: inventário vinculado '
                                'à Inventory Planning API não foi sobrescrito pela planilha.'
                            )
                        else:
                            for key, value in defaults.items():
                                setattr(inventario, key, value)
                            if cliente.sigla == 'OXX' and tipo_inventario == 'T':
                                inventario.base = base
                            inventario.save()
                            atualizados += 1
                    else:
                        contador += 1

                    inventarios_importados_ids.add(inventario.id)
                    escopos_importados.add((data_inicio.year, data_inicio.month, base.id))
                    if cliente.sigla == 'OXX' and tipo_inventario == 'T':
                        monitoramento_chaves_afetadas.add((
                            base.empresa_id,
                            loja_normalizada,
                            data_inicio,
                        ))

                resumo_importacao['inventarios_criados'] += contador
                resumo_importacao['inventarios_atualizados'] += atualizados
                resumo_importacao['abas'].append({
                    'nome': aba_nome,
                    'criados': contador,
                    'atualizados': atualizados,
                })


            removidos_revisao = 0
            for ano, mes, base_id in escopos_importados:
                obsoletos = (
                    Inventario.objects
                    .filter(
                        base_id=base_id,
                        data_inicio__year=ano,
                        data_inicio__month=mes,
                        status='PLANEJADO',
                        checklists__isnull=True,
                    )
                    .filter(planning_event_binding__isnull=True)
                    .exclude(id__in=inventarios_importados_ids)
                )
                monitorados_ids = obsoletos.filter(
                    Q(identidade_monitoramento__isnull=False)
                    | Q(ciclos_monitoramento__isnull=False)
                    | Q(eventos_monitoramento__isnull=False)
                    | Q(estado_monitoramento__isnull=False)
                ).values_list('pk', flat=True).distinct()
                preservados = obsoletos.filter(pk__in=monitorados_ids).count()
                if preservados:
                    resumo_importacao['preservados_monitoramento'] += preservados
                    adicionar_aviso_importacao(
                        resumo_importacao,
                        f'{preservados} inventário(s) ausente(s) da revisão foram '
                        'preservados por possuírem histórico de monitoramento.'
                    )
                removiveis = obsoletos.exclude(pk__in=monitorados_ids)
                quantidade = removiveis.count()
                if quantidade:
                    removiveis.delete()
                    removidos_revisao += quantidade

            if removidos_revisao:
                messages.info(
                    request,
                    f'{removidos_revisao} inventários planejados ausentes da revisão atual foram removidos.'
                )

            resumo_importacao['removidos'] = removidos_revisao
            if monitoramento_chaves_afetadas:
                from monitoramento.services.ingestao import reprocessar_pendencias_afetadas
                reprocessamento = reprocessar_pendencias_afetadas(
                    monitoramento_chaves_afetadas
                )
                resumo_importacao['pendencias_monitoramento_reprocessadas'] = (
                    reprocessamento['reprocessadas']
                )
                resumo_importacao['pendencias_monitoramento_aplicadas'] = (
                    reprocessamento['aplicadas']
                )
            request.session['resumo_importacao_excel'] = resumo_importacao
            messages.success(request, 'Importação concluída!')
            return redirect('insumos:importar_excel')

    resumo_importacao = request.session.pop('resumo_importacao_excel', None)
    return render(request, 'insumos/importar_excel.html', {
        'resumo_importacao': resumo_importacao,
        'escopo_integracao': execution_scope.kind,
        'empresas_importacao': empresas_importacao,
    })

@login_required
def inventario_detalhes(request, inventario_id):
    inventario = get_object_or_404(
        InsumosTenantPolicy.inventories(
            request.user,
            Inventario.objects.select_related('cliente', 'base__empresa'),
        ),
        pk=inventario_id,
    )
    data = {
        'cliente': f"{inventario.cliente.sigla} - {inventario.cliente.nome}",
        'sigla': inventario.cliente.sigla,
        'loja': inventario.loja,
        'base': inventario.base.nome,
        'data': inventario.data_inicio.strftime('%d/%m/%Y'),
        'endereco': inventario.endereco or '',
        'bairro': inventario.bairro or '',
        'cidade': inventario.cidade or '',
        'lider': inventario.lider or '',
        'ponto_encontro': inventario.ponto_encontro or '',
        'horario_ponto': (
            inventario.horario_ponto.strftime('%H:%M')
            if inventario.horario_ponto else ''
        ),
        'horario_inicio': (
            inventario.horario_inicio.strftime('%H:%M')
            if inventario.horario_inicio else ''
        ),
        'pessoas': inventario.pessoas,
        'limites_equipamentos': {
            f'categoria_{category.pk}': ChecklistCatalogService.limit(category, inventario.pessoas)
            for category in ChecklistCatalogService.categories(inventario.base)
        },
        'saldos_equipamentos': {
            f'categoria_{category.pk}': ChecklistService.saldo_equipamentos_categoria(inventario.base, category.nome)
            for category in ChecklistCatalogService.categories(inventario.base)
        },
    }
    return JsonResponse(data)

@login_required
def media_pecas_por_cliente(request):

    inventarios = InsumosTenantPolicy.inventories(
        request.user,
        Inventario.objects.filter(status='FINALIZADO'),
    )

    total = 0
    count = 0
    for inv in inventarios:
        previsao = inv.dados_brutos.get('PREVISÃO DE PEÇAS')
        if previsao and isinstance(previsao, (int, float)):
            total += previsao
            count += 1

    media = total / count if count > 0 else 0
    return JsonResponse({'media_pecas': media})

@login_required
def planejamento_inventarios(request):
    perfil = request.user.perfil
    if not (
        request.user.is_superuser
        or perfil.is_admin
        or perfil.is_planejamento_insumos
        or perfil.is_executivo_insumos
    ):
        raise PermissionDenied('Sem permissão para visualizar o planejamento.')
    inventarios = InsumosTenantPolicy.inventories(
        request.user,
        Inventario.objects.filter(status='PLANEJADO'),
    )
    dados = []
    for inv in inventarios:
        dados.append({
            'cliente': inv.cliente.sigla,
            'loja': inv.loja,
            'data': inv.data_inicio,
            'tipo': inv.dados_brutos.get('TIPO'),
            'pessoas': inv.dados_brutos.get('PESSOAS'),
            'lider': inv.dados_brutos.get('LÍDER'),
            'previsao_pecas': inv.dados_brutos.get('PREVISÃO DE PEÇAS'),
            'prod_media': inv.dados_brutos.get('PROD MÉDIA'),
            'observacao': inv.dados_brutos.get('OBSERVAÇÃO'),
        })
    return render(request, 'planejamento.html', {'inventarios': dados})

@login_required
def gerenciar_inventarios(request):
    perfil = request.user.perfil
    if not (perfil.is_admin or perfil.is_planejamento_insumos):
        messages.error(request, 'Acesso restrito a administradores e planejamento.')
        return redirect('estoque:index')

    # Filtros
    cliente_id = request.GET.get('cliente')
    regional_id = request.GET.get('regional')
    status_filter = request.GET.get('status')
    hoje = timezone.localdate().isoformat()
    data_dia = request.GET.get('data') or hoje
    data_inicio = request.GET.get('data_inicio')
    data_fim = request.GET.get('data_fim')

    inventarios = InsumosTenantPolicy.inventories(
        request.user,
        Inventario.objects
        .select_related('cliente', 'base')
        .only(
            'id', 'cliente__sigla', 'cliente__nome', 'base__nome', 'criado_por_id',
            'loja', 'data_inicio', 'status', 'endereco', 'bairro', 'cidade',
            'lider', 'ponto_encontro', 'previsao_pecas', 'bid', 'cnpj', 'chave',
        ),
    )

    if cliente_id:
        inventarios = inventarios.filter(cliente_id=cliente_id)
    if regional_id:
        inventarios = inventarios.filter(base_id=regional_id)
    if status_filter:
        inventarios = inventarios.filter(status=status_filter)
    if data_dia and not data_inicio and not data_fim:
        inventarios = inventarios.filter(data_inicio=data_dia)
    elif data_inicio:
        inventarios = inventarios.filter(data_inicio__gte=data_inicio)
    if data_fim:
        inventarios = inventarios.filter(data_inicio__lte=data_fim)

    inventarios = inventarios.order_by('-data_inicio', 'cliente__sigla', 'loja')
    total_inventarios = inventarios.count()
    paginator = Paginator(inventarios, 50)
    page_obj = paginator.get_page(request.GET.get('page'))
    query_params = request.GET.copy()
    query_params.pop('page', None)

    context = {
        'inventarios': page_obj.object_list,
        'page_obj': page_obj,
        'total_inventarios': total_inventarios,
        'querystring': query_params.urlencode(),
        'clientes': Cliente.objects.filter(ativo=True).order_by('sigla'),
        'regionais': InsumosTenantPolicy.bases(
            request.user,
            resource=InsumosTenantPolicy.INVENTORIES,
        ).order_by('nome'),
        'status_choices': Inventario.STATUS,
        'filtro_cliente': cliente_id,
        'filtro_regional': regional_id,
        'filtro_status': status_filter,
        'filtro_data': data_dia,
    }
    return render(request, 'insumos/gerenciar_inventarios.html', context)

@login_required
def lista_inventarios(request):
    # Filtros via GET
    sigla = request.GET.get('sigla', '')
    loja = request.GET.get('loja', '')
    hoje = timezone.localdate().isoformat()
    data_dia = request.GET.get('data') or hoje
    data_inicio = request.GET.get('data_inicio')
    data_fim = request.GET.get('data_fim')
    regional_id = request.GET.get('regional', '')

    inventarios = InsumosTenantPolicy.inventories(
        request.user,
        Inventario.objects.select_related('cliente', 'base'),
    )
    inventarios = inventarios.only(
        'id', 'cliente__sigla', 'cliente__nome', 'base__nome',
        'loja', 'data_inicio', 'status', 'pessoas', 'tipo',
        'lider', 'ponto_encontro', 'previsao_pecas', 'bid', 'cidade',
    )

    # Aplicar filtros
    if sigla:
        inventarios = inventarios.filter(cliente__sigla__icontains=sigla)
    if loja:
        inventarios = inventarios.filter(loja__icontains=loja)
    if data_dia and not data_inicio and not data_fim:
        inventarios = inventarios.filter(data_inicio=data_dia)
    elif data_inicio:
        inventarios = inventarios.filter(data_inicio__gte=data_inicio)
    if data_fim:
        inventarios = inventarios.filter(data_inicio__lte=data_fim)
    if regional_id:
        inventarios = inventarios.filter(base_id=regional_id)

    # Ordenar por data mais recente
    inventarios = inventarios.order_by('-data_inicio', 'cliente__sigla', 'loja')
    total_inventarios = inventarios.count()
    paginator = Paginator(inventarios, 50)
    page_obj = paginator.get_page(request.GET.get('page'))
    query_params = request.GET.copy()
    query_params.pop('page', None)

    regionais = InsumosTenantPolicy.bases(
        request.user,
        resource=InsumosTenantPolicy.INVENTORIES,
    ).order_by('nome')

    context = {
        'inventarios': page_obj.object_list,
        'page_obj': page_obj,
        'total_inventarios': total_inventarios,
        'querystring': query_params.urlencode(),
        'regionais': regionais,
        'perfil': request.user.perfil,
        'filtros': {
            'sigla': sigla,
            'loja': loja,
            'data': data_dia,
            'regional_id': regional_id,
        }
    }
    return render(request, 'insumos/lista_inventarios.html', context)

@login_required
def editar_inventario(request, pk):
    inventario = get_object_or_404(
        InsumosTenantPolicy.inventories(
            request.user,
            Inventario.objects.select_related('base__empresa'),
            action=InsumosTenantPolicy.EDIT,
        ),
        pk=pk,
    )
    perfil = request.user.perfil
    pode_editar = perfil.is_admin or perfil.is_gestor or perfil.is_planejamento_insumos
    if not pode_editar:
        messages.error(request, 'Você não tem permissão para editar.')
        return redirect('insumos:lista_inventarios')
    if request.method == 'POST':
        form = InventarioForm(request.POST, instance=inventario)
        if form.is_valid():
            # Atualiza campos principais
            inventario = form.save(commit=False)
            # Atualiza dados_brutos com os campos dinâmicos
            from integracao.models import InventoryPlanningEventBinding
            sincronizado = InventoryPlanningEventBinding.objects.filter(
                inventory=inventario
            ).exists()
            if not sincronizado:
                dados = {}
                for key, value in request.POST.items():
                    if key.startswith('campo_'):
                        nome_campo = key.replace('campo_', '')
                        dados[nome_campo] = value
                inventario.dados_brutos = dados
            inventario.save()
            messages.success(request, 'Inventário atualizado com sucesso.')
            return redirect('insumos:lista_inventarios')
    else:
        form = InventarioForm(instance=inventario)

    return render(request, 'insumos/editar_inventario.html', {
        'form': form,
        'inventario': inventario
    })

@login_required
def editar_inventario_modal(request, inventario_id):
    if not request.user.perfil.is_admin:
        return JsonResponse({'error': 'Acesso negado'}, status=403)

    inventario = get_object_or_404(
        InsumosTenantPolicy.inventories(
            request.user,
            Inventario.objects.select_related('base__empresa'),
            action=InsumosTenantPolicy.EDIT,
        ),
        pk=inventario_id,
    )
    if request.method == 'POST':
        form = InventarioForm(request.POST, instance=inventario)
        if form.is_valid():
            form.save()
            return JsonResponse({'success': True})
        return JsonResponse({'errors': form.errors}, status=400)

    from django.template.loader import render_to_string
    form = InventarioForm(instance=inventario)
    html = render_to_string('insumos/partials/editar_inventario.html', {'form': form, 'inventario': inventario})
    return JsonResponse({'html': html})

@login_required
def exportar_excel(request):
    """Exporta todos os inventários para um arquivo Excel no mesmo formato do importado."""

    inventarios = InsumosTenantPolicy.inventories(
        request.user,
        Inventario.objects.filter(
            status__in=['PLANEJADO', 'EM_ANDAMENTO']
        ).select_related('cliente', 'base'),
        action=InsumosTenantPolicy.EXPORT,
    )

    # Criar workbook
    wb = openpyxl.Workbook()

    # --- ABA 1: Siglas e Tipos ---
    ws_siglas = wb.active
    ws_siglas.title = "Siglas e Tipos"

    # Cabeçalho
    cabecalho_siglas = ['SIGLA', 'CLIENTE', 'SEGMENTO', 'STATUS', '', '2026', 'TOTAL CLIENTES', '', '', 'TIPO',
                        'DESCRIÇÃO']
    ws_siglas.append(cabecalho_siglas)

    # Dados dos clientes ativos
    clientes = Cliente.objects.filter(
        ativo=True,
        inventarios__in=inventarios,
    ).distinct().order_by('sigla')
    for cliente in clientes:
        ws_siglas.append([
            cliente.sigla,
            cliente.nome,
            '',  # SEGMENTO (se não tiver, deixar em branco)
            'ATIVO',
            '',
            '',
            '',
            '',
            '',
            '',
            ''
        ])

    # --- ABA 2: Alterações (opcional, pode deixar vazia ou com cabeçalho) ---
    ws_alteracoes = wb.create_sheet("Alterações")
    ws_alteracoes.append(['', 'REGISTRO DE ALTERAÇÕES - ' + datetime.now().strftime('%B %Y').upper()])
    ws_alteracoes.append(
        ['', 'Revisão', 'Data', 'Cliente', 'Nº da Loja', 'Descrição da Alteração', 'Regional', 'Solicitante', 'Obs.'])
    # Deixar vazio ou adicionar dados se tiver histórico de alterações

    # --- ABA 3: Dados do mês atual (ex: JUN) ---
    mes_atual = datetime.now().strftime('%b').upper()  # Ex: "JUN"
    aba_principal = mes_atual

    # Verificar se a aba já existe (se criamos "Siglas e Tipos" e "Alterações", a próxima é a 3ª)
    # Como já temos 2 abas, a próxima será a terceira
    ws_principal = wb.create_sheet(aba_principal)

    # Cabeçalho da planilha principal (mesmo do arquivo importado)
    cabecalho_principal = [
        '', 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20,
        21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35
    ]
    ws_principal.append(cabecalho_principal)

    # Segunda linha: cabeçalho das colunas (igual ao Excel)
    cabecalho_colunas = [
        '#', 'SIGLA', 'Nº DA LOJA', 'DATA', 'ENDEREÇO', 'BAIRRO/NOME DA LOJA', 'CIDADE', 'REGIONAL',
        'TIPO', 'PESSOAS', 'OBSERVAÇÃO', 'LÍDER', 'PONTO DE ENCONTRO', 'HORÁRIO DO PONTO DE ENCONTRO',
        'HORÁRIO DE INÍCIO', 'TIPO DA VISITA', 'RESPONSÁVEL PELA VISITA', 'DATA DA VISITA',
        'HORÁRIO DA VISITA', 'RELATÓRIO DE VISITA', 'PREP', 'HISTÓRICO EQUIPE', 'HISTÓRICO PEÇAS',
        'HISTÓRICO SATISFAÇÃO', 'HISTÓRICO PREPARAÇÃO', 'HISTÓRICO LÍDER', 'HISTÓRICO DATA',
        'EQUIPE PLAN', 'PREVISÃO DE PEÇAS', 'PROD MÉDIA', 'BID', 'CNPJ', 'CEP', 'ENVIO DA ESCALA', 'CHAVE'
    ]
    ws_principal.append(cabecalho_colunas)

    # Dados dos inventários (apenas os que estão planejados ou em andamento, ou todos?)
    # Ordenar por data e cliente
    inventarios = inventarios.order_by('data_inicio', 'cliente__sigla')

    # Para cada inventário, criar uma linha no Excel
    for idx, inv in enumerate(inventarios, start=1):
        # Usar os dados do banco ou, se existir, os dados brutos salvos
        dados = inv.dados_brutos if inv.dados_brutos else {}

        linha = [
            idx,  # #
            inv.cliente.sigla,
            inv.loja,
            inv.data_inicio.strftime('%Y-%m-%d') if inv.data_inicio else '',
            inv.endereco or '',
            inv.bairro or '',
            inv.cidade or '',
            inv.base.nome,
            inv.tipo or dados.get('TIPO', ''),
            inv.pessoas or dados.get('PESSOAS', ''),
            inv.observacao or dados.get('OBSERVAÇÃO', ''),
            inv.lider or dados.get('LÍDER', ''),
            inv.ponto_encontro or dados.get('PONTO DE ENCONTRO', ''),
            inv.horario_ponto.strftime('%H:%M:%S') if inv.horario_ponto else dados.get('HORÁRIO DO PONTO DE ENCONTRO',
                                                                                       ''),
            inv.horario_inicio.strftime('%H:%M:%S') if inv.horario_inicio else dados.get('HORÁRIO DE INÍCIO', ''),
            inv.tipo_visita or dados.get('TIPO DA VISITA', ''),
            inv.responsavel_visita or dados.get('RESPONSÁVEL PELA VISITA', ''),
            inv.data_visita.strftime('%Y-%m-%d') if inv.data_visita else dados.get('DATA DA VISITA', ''),
            inv.horario_visita.strftime('%H:%M:%S') if inv.horario_visita else dados.get('HORÁRIO DA VISITA', ''),
            inv.relatorio_visita or dados.get('RELATÓRIO DE VISITA', ''),
            inv.prep or dados.get('PREP', ''),
            inv.historico_equipe or dados.get('HISTÓRICO EQUIPE', ''),
            inv.historico_pecas or dados.get('HISTÓRICO PEÇAS', ''),
            inv.historico_satisfacao or dados.get('HISTÓRICO SATISFAÇÃO', ''),
            inv.historico_preparacao or dados.get('HISTÓRICO PREPARAÇÃO', ''),
            inv.historico_lider or dados.get('HISTÓRICO LÍDER', ''),
            inv.historico_data.strftime('%Y-%m-%d') if inv.historico_data else dados.get('HISTÓRICO DATA', ''),
            inv.equipe_plan or dados.get('EQUIPE PLAN', ''),
            inv.previsao_pecas or dados.get('PREVISÃO DE PEÇAS', ''),
            inv.prod_media or dados.get('PROD MÉDIA', ''),
            inv.bid or dados.get('BID', ''),
            inv.cnpj or dados.get('CNPJ', ''),
            inv.cep or dados.get('CEP', ''),
            inv.envio_escala.strftime('%Y-%m-%d') if inv.envio_escala else dados.get('ENVIO DA ESCALA', ''),
            inv.chave or dados.get('CHAVE', ''),
        ]

        # Garantir que a linha tenha exatamente 35 colunas
        while len(linha) < 35:
            linha.append('')
        ws_principal.append(linha)

    # --- ABA 4: Aba OXX (se houver inventários OXX) ---
    inventarios_oxx = inventarios.filter(cliente__sigla='OXX')
    if inventarios_oxx.exists():
        aba_oxx = mes_atual + " OXX"
        ws_oxx = wb.create_sheet(aba_oxx)

        # Cabeçalho igual ao da aba principal
        ws_oxx.append(cabecalho_principal)
        ws_oxx.append(cabecalho_colunas)

        for idx, inv in enumerate(inventarios_oxx, start=1):
            dados = inv.dados_brutos if inv.dados_brutos else {}
            linha = [
                idx,
                inv.cliente.sigla,
                inv.loja,
                inv.data_inicio.strftime('%Y-%m-%d') if inv.data_inicio else '',
                inv.endereco or '',
                inv.bairro or '',
                inv.cidade or '',
                inv.base.nome,
                inv.tipo or dados.get('TIPO', ''),
                inv.pessoas or dados.get('PESSOAS', ''),
                inv.observacao or dados.get('OBSERVAÇÃO', ''),
                inv.lider or dados.get('LÍDER', ''),
                inv.ponto_encontro or dados.get('PONTO DE ENCONTRO', ''),
                inv.horario_ponto.strftime('%H:%M:%S') if inv.horario_ponto else dados.get(
                    'HORÁRIO DO PONTO DE ENCONTRO', ''),
                inv.horario_inicio.strftime('%H:%M:%S') if inv.horario_inicio else dados.get('HORÁRIO DE INÍCIO', ''),
                inv.tipo_visita or dados.get('TIPO DA VISITA', ''),
                inv.responsavel_visita or dados.get('RESPONSÁVEL PELA VISITA', ''),
                inv.data_visita.strftime('%Y-%m-%d') if inv.data_visita else dados.get('DATA DA VISITA', ''),
                inv.horario_visita.strftime('%H:%M:%S') if inv.horario_visita else dados.get('HORÁRIO DA VISITA', ''),
                inv.relatorio_visita or dados.get('RELATÓRIO DE VISITA', ''),
                inv.prep or dados.get('PREP', ''),
                inv.historico_equipe or dados.get('HISTÓRICO EQUIPE', ''),
                inv.historico_pecas or dados.get('HISTÓRICO PEÇAS', ''),
                inv.historico_satisfacao or dados.get('HISTÓRICO SATISFAÇÃO', ''),
                inv.historico_preparacao or dados.get('HISTÓRICO PREPARAÇÃO', ''),
                inv.historico_lider or dados.get('HISTÓRICO LÍDER', ''),
                inv.historico_data.strftime('%Y-%m-%d') if inv.historico_data else dados.get('HISTÓRICO DATA', ''),
                inv.equipe_plan or dados.get('EQUIPE PLAN', ''),
                inv.previsao_pecas or dados.get('PREVISÃO DE PEÇAS', ''),
                inv.prod_media or dados.get('PROD MÉDIA', ''),
                inv.bid or dados.get('BID', ''),
                inv.cnpj or dados.get('CNPJ', ''),
                inv.cep or dados.get('CEP', ''),
                inv.envio_escala.strftime('%Y-%m-%d') if inv.envio_escala else dados.get('ENVIO DA ESCALA', ''),
                inv.chave or dados.get('CHAVE', ''),
            ]
            while len(linha) < 35:
                linha.append('')
            ws_oxx.append(linha)

    # --- Salvar arquivo ---
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    nome_arquivo = f'inventarios_{datetime.now().strftime("%Y_%m_%d")}.xlsx'
    response['Content-Disposition'] = f'attachment; filename="{nome_arquivo}"'

    wb.save(response)
    return response

@login_required
def insumos_por_base(request):
    if not _permissao_ou_perfil(
        request.user, 'insumos.preencher_checklists', 'admin', 'gestor'
    ):
        raise PermissionDenied
    base_id = request.GET.get('base_id')
    if not base_id:
        return JsonResponse({'insumos': []})

    base = get_object_or_404(
        InsumosTenantPolicy.bases(
            request.user,
            resource=InsumosTenantPolicy.CHECKLISTS,
            queryset=Base.objects.select_related('empresa'),
        ),
        pk=base_id,
    )

    data = [
        {
            'id': item['id'],
            'descricao': item['descricao'],
            'categoria': item['categoria'],
            'unidade': item['insumo'].unidade_medida,
            'saldo': float(item['saldo']),
        }
        for item in ChecklistService.insumos_disponiveis_para_checklist(base)
    ]
    return JsonResponse({'insumos': data})

@login_required
def lista_checklists(request):
    checklists = InsumosTenantPolicy.checklists(
        request.user,
        ChecklistDiario.objects
        .select_related(
            "inventario",
            "inventario__cliente",
            "inventario__base",
            "criado_por",
        )
        .order_by("-data_inicio", "-id"),
    )


    # PARÂMETROS DOS FILTROS
    pesquisa = request.GET.get("q", "").strip()
    status = request.GET.get("status", "").strip()
    data_inicio = request.GET.get("data_inicio", "").strip()
    data_fim = request.GET.get("data_fim", "").strip()
    por_pagina = request.GET.get("por_pagina", "10").strip()


    # PESQUISA GERAL
    if pesquisa:
        filtros_pesquisa = (
            Q(inventario__cliente__sigla__icontains=pesquisa)
            | Q(inventario__cliente__nome__icontains=pesquisa)
            | Q(inventario__base__nome__icontains=pesquisa)
            | Q(inventario__loja__icontains=pesquisa)
            | Q(criado_por__username__icontains=pesquisa)
        )

        if pesquisa.isdigit():
            filtros_pesquisa |= Q(id=int(pesquisa))

        checklists = checklists.filter(filtros_pesquisa)


    # FILTRO POR DATA INICIAL
    if data_inicio:
        try:
            data_inicio_convertida = datetime.strptime(
                data_inicio,
                "%Y-%m-%d",
            ).date()

            checklists = checklists.filter(
                data_inicio__date__gte=data_inicio_convertida
            )
        except ValueError:
            data_inicio = ""


    # FILTRO POR DATA FINAL
    if data_fim:
        try:
            data_fim_convertida = datetime.strptime(
                data_fim,
                "%Y-%m-%d",
            ).date()

            checklists = checklists.filter(
                data_inicio__date__lte=data_fim_convertida
            )
        except ValueError:
            data_fim = ""


    # CARDS DE RESUMO
    # Os contadores respeitam as permissões, pesquisa e período.
    queryset_resumo = checklists

    resumo = {
        "total": queryset_resumo.count(),
        "abertos": queryset_resumo.filter(
            status="ABERTO"
        ).count(),
        "em_execucao": queryset_resumo.filter(
            status="EM_EXECUCAO"
        ).count(),
        "finalizados": queryset_resumo.filter(
            status="FINALIZADO"
        ).count(),
    }


    # FILTRO POR STATUS
    # Aplicado após os cards para não zerar os outros contadores.
    status_validos = {
        "ABERTO",
        "EM_EXECUCAO",
        "FINALIZADO",
    }

    if status in status_validos:
        checklists = checklists.filter(status=status)
    else:
        status = ""


    # PAGINAÇÃO
    opcoes_por_pagina = {10, 25, 50}

    try:
        por_pagina_int = int(por_pagina)
    except (TypeError, ValueError):
        por_pagina_int = 10

    if por_pagina_int not in opcoes_por_pagina:
        por_pagina_int = 10

    paginator = Paginator(checklists, por_pagina_int)
    pagina = request.GET.get("page")
    page_obj = paginator.get_page(pagina)

    # Preserva os filtros durante a paginação.
    parametros = request.GET.copy()
    parametros.pop("page", None)

    context = {
        "checklists": page_obj,
        "page_obj": page_obj,
        "resumo": resumo,
        "pesquisa": pesquisa,
        "status_selecionado": status,
        "data_inicio": data_inicio,
        "data_fim": data_fim,
        "por_pagina": por_pagina_int,
        "query_string": parametros.urlencode(),
    }

    return render(
        request,
        "insumos/lista_checklists.html",
        context,
    )

@login_required
@require_POST
def finalizar_checklist(request, pk):
    checklist = get_object_or_404(
        InsumosTenantPolicy.checklists(
            request.user,
            ChecklistDiario.objects.select_related(
                'inventario__base__empresa', 'inventario__cliente'
            ),
            action=InsumosTenantPolicy.EDIT,
        ),
        pk=pk,
    )

    # Verifica permissão (admin, gestor, ou responsável)
    if not (
        _permissao_ou_perfil(
            request.user, 'insumos.finalizar_checklists', 'admin', 'gestor'
        )
        or checklist.responsavel_id == request.user.pk
    ):
        raise PermissionDenied

    # Verifica se já está finalizado
    if checklist.status == 'FINALIZADO':
        messages.warning(request, 'Este checklist já foi finalizado.')
        return redirect('insumos:lista_checklists')

    try:
        with transaction.atomic():
            ChecklistService.finalizar(checklist=checklist, usuario=request.user)
        messages.success(request, f'Checklist #{checklist.id} finalizado com sucesso!')
    except ValueError as e:
        messages.error(request, f'Erro ao finalizar checklist: {str(e)}')
    except Exception as e:
        messages.error(request, f'Erro inesperado: {str(e)}')

    return redirect('insumos:lista_checklists')


@login_required
@require_POST
def reabrir_checklist(request, pk):
    checklist = get_object_or_404(
        InsumosTenantPolicy.checklists(
            request.user,
            ChecklistDiario.objects.select_related(
                'inventario__base__empresa', 'inventario__cliente'
            ),
            action=InsumosTenantPolicy.EDIT,
        ),
        pk=pk,
    )
    if not _permissao_ou_perfil(
        request.user, 'insumos.reabrir_checklists', 'admin'
    ):
        raise PermissionDenied
    try:
        ChecklistService.reabrir(checklist=checklist, usuario=request.user)
    except ValueError as exc:
        messages.error(request, f'Não foi possível reabrir o checklist: {exc}')
    else:
        messages.success(request, f'Checklist #{checklist.pk} reaberto com segurança.')
    return redirect('insumos:checklist_detail', pk=checklist.pk)

@login_required
def checklist_detail(request, pk):
    checklist = get_object_or_404(
        InsumosTenantPolicy.checklists(
            request.user,
            ChecklistDiario.objects.select_related(
                'inventario__cliente',
                'inventario__base',
                'inventario__base__empresa',
            ),
        ),
        pk=pk
    )

    perfil = request.user.perfil
    if not _permissao_ou_perfil(
        request.user, 'insumos.visualizar_checklists', 'admin', 'gestor', 'operador'
    ):
        raise PermissionDenied

    equipamentos_checklist = list(
        checklist.equipamentos_utilizados
        .select_related('equipamento__produto')
        .order_by('equipamento__produto__categoria', 'equipamento__patrimonio')
    )

    equipamentos_por_categoria = defaultdict(list)

    for item_equip in equipamentos_checklist:
        categoria = (
            item_equip.equipamento.produto.categoria
            if item_equip.equipamento.produto
            else 'Equipamentos'
        )
        chave = categoria.lower().replace(' ', '_')
        equipamentos_por_categoria[chave].append(item_equip)

    quantitativos = list(
        checklist.equipamentos_quantitativos.order_by('categoria')
    )
    quantitativos_por_chave = {
        registro.categoria.lower().replace(' ', '_'): registro
        for registro in quantitativos
    }

    if request.method == 'POST':
        if not (
            _permissao_ou_perfil(
                request.user, 'insumos.preencher_checklists', 'admin', 'gestor'
            )
            or checklist.responsavel_id == request.user.pk
        ):
            raise PermissionDenied
        if checklist.status == 'FINALIZADO':
            messages.warning(request, 'Este checklist já foi finalizado.')
            return redirect('insumos:checklist_detail', pk=checklist.pk)

        try:
            with transaction.atomic():

                # INSUMOS
                for item in checklist.itens.select_related('insumo'):
                    retornada = request.POST.get(f'retornada_{item.id}', '').strip()

                    if retornada != '':
                        ChecklistService.atualizar_retorno_item(
                            item=item,
                            retornada=retornada,
                        )

                # EQUIPAMENTOS
                for chave, itens_categoria in equipamentos_por_categoria.items():
                    valor_retornado = request.POST.get(
                        f'equip_qtd_retornada_{chave}',
                        ''
                    ).strip()

                    if valor_retornado == '':
                        continue

                    try:
                        quantidade_retornada = int(valor_retornado)
                    except ValueError:
                        raise ValueError(
                            'Quantidade retornada de equipamentos inválida.'
                        )

                    registro_quantitativo = quantitativos_por_chave.get(chave)
                    quantidade_enviada = (
                        registro_quantitativo.quantidade_enviada
                        if registro_quantitativo
                        else len(itens_categoria)
                    )

                    if quantidade_retornada < 0 or quantidade_retornada > quantidade_enviada:
                        raise ValueError(
                            'Quantidade retornada de equipamentos deve ficar entre zero e a quantidade enviada.'
                        )

                    ids_ocorrencia = {
                        int(equip_id)
                        for equip_id in request.POST.getlist(f'equip_ocorrencia_{chave}')
                        if str(equip_id).isdigit()
                    }

                    quantidade_divergente = quantidade_enviada - quantidade_retornada

                    if len(ids_ocorrencia) > quantidade_divergente:
                        produto = itens_categoria[0].equipamento.produto
                        categoria_label = (
                            produto.get_categoria_display()
                            if produto
                            else 'Equipamentos'
                        )

                        raise ValueError(
                            f'Foram informadas mais ocorrências individualizadas do que a divergência de {categoria_label}.'
                        )

                    for item_equip in itens_categoria:
                        if item_equip.id in ids_ocorrencia:
                            status_retorno = request.POST.get(
                                f'equip_ocorrencia_status_{item_equip.id}',
                                ''
                            ).strip()

                            observacao = request.POST.get(
                                f'equip_ocorrencia_obs_{item_equip.id}',
                                ''
                            ).strip()

                            if status_retorno in ('', 'PENDENTE', 'RETORNADO'):
                                raise ValueError(
                                    'Selecione o motivo da ocorrência do equipamento.'
                                )

                            if not observacao:
                                raise ValueError(
                                    'Informe a observação da ocorrência do equipamento.'
                                )

                            ChecklistService.resolver_retorno_equipamento(
                                item_equip=item_equip,
                                status_retorno=status_retorno,
                                observacao=observacao,
                                usuario=request.user,
                            )
                        else:
                            ChecklistService.resolver_retorno_equipamento(
                                item_equip=item_equip,
                                status_retorno='RETORNADO',
                                observacao='',
                                usuario=request.user,
                            )

                    if registro_quantitativo:
                        ChecklistService.atualizar_retorno_equipamentos_quantitativo(
                            registro=registro_quantitativo,
                            quantidade=quantidade_retornada,
                            usuario=request.user,
                        )

                categorias_com_itens = set(equipamentos_por_categoria)
                for chave, registro_quantitativo in quantitativos_por_chave.items():
                    if chave in categorias_com_itens:
                        continue
                    valor_retornado = request.POST.get(
                        f'equip_qtd_retornada_{chave}', ''
                    ).strip()
                    if valor_retornado != '':
                        ChecklistService.atualizar_retorno_equipamentos_quantitativo(
                            registro=registro_quantitativo,
                            quantidade=valor_retornado,
                            usuario=request.user,
                        )

                # TAGS
                for item_lote in checklist.lotes_tags_movimentados.select_related('lote'):
                    valor_final = request.POST.get(
                        f'tag_final_item_{item_lote.id}',
                        ''
                    ).strip()

                    if valor_final:
                        ChecklistService.atualizar_retorno_lote_tag(
                            item_lote=item_lote,
                            numero_final_utilizado=valor_final,
                        )

                if request.POST.get('acao') == 'finalizar':
                    ChecklistService.finalizar(
                        checklist=checklist,
                        usuario=request.user,
                    )
                    messages.success(
                        request,
                        f'Checklist #{checklist.id} finalizado com sucesso!'
                    )
                    return redirect('insumos:lista_checklists')

                messages.success(request, 'Retorno do checklist salvo com sucesso.')

        except ValueError as e:
            messages.error(request, f'Erro no retorno do checklist: {str(e)}')
        except Exception as e:
            messages.error(request, f'Erro inesperado: {str(e)}')

        return redirect('insumos:checklist_detail', pk=checklist.pk)

    tags = (
        checklist.lotes_tags_movimentados
        .select_related('lote', 'rolo')
        .order_by('lote__numero_inicial', 'numero_inicial_utilizado')
    )
    tags_insumos = (
        checklist.itens
        .select_related('insumo', 'insumo__categoria')
        .filter(insumo__categoria__nome='TAGS')
        .order_by('insumo__descricao')
    )

    equipamentos_grupos = []
    categorias_adicionadas = set()

    for registro in quantitativos:
        chave = registro.categoria.lower().replace(' ', '_')
        itens_categoria = equipamentos_por_categoria.get(chave, [])
        categorias_adicionadas.add(chave)
        equipamentos_grupos.append({
            'key': chave,
            'categoria': registro.get_categoria_display(),
            'enviados': registro.quantidade_enviada,
            'identificados': registro.quantidade_identificada,
            'retornados': (
                registro.quantidade_retornada
                if registro.status_retorno == ChecklistEquipamentoQuantidade.StatusRetorno.CONFERIDO
                else registro.quantidade_enviada
            ),
            'itens': itens_categoria,
        })

    for chave, itens_categoria in equipamentos_por_categoria.items():
        if chave in categorias_adicionadas:
            continue
        resolvidos = [
            item
            for item in itens_categoria
            if item.status_retorno != 'PENDENTE'
        ]

        retornados = sum(
            1
            for item in itens_categoria
            if item.status_retorno == 'RETORNADO'
        )

        equipamentos_grupos.append({
            'key': chave,
            'categoria': (
                itens_categoria[0].equipamento.produto.get_categoria_display()
                if itens_categoria[0].equipamento.produto
                else 'Equipamentos'
            ),
            'enviados': len(itens_categoria),
            'retornados': retornados if resolvidos else len(itens_categoria),
            'itens': itens_categoria,
        })

    context = {
        'checklist': checklist,
        'itens': (
            checklist.itens
            .select_related('insumo', 'insumo__categoria')
            .exclude(insumo__categoria__nome='TAGS')
        ),
        'equipamentos': equipamentos_checklist,
        'equipamentos_grupos': equipamentos_grupos,
        'tags': tags,
        'tags_insumos': tags_insumos,
        'total_tags_utilizadas': sum(
            tag.quantidade_utilizada or 0
            for tag in tags
        ) + sum(
            item.quantidade_utilizada or 0
            for item in tags_insumos
        ),
        'pode_reabrir': _permissao_ou_perfil(
            request.user, 'insumos.reabrir_checklists', 'admin'
        ),
    }

    return render(request, 'insumos/checklist_detail.html', context)

@login_required
def imprimir_checklist(request, pk):
    checklist = get_object_or_404(
        InsumosTenantPolicy.checklists(
            request.user,
            ChecklistDiario.objects.select_related(
                'inventario__cliente',
                'inventario__base',
                'inventario__base__empresa',
                'responsavel',
            ),
            action=InsumosTenantPolicy.EXPORT,
        ),
        pk=pk,
    )
    if not _permissao_ou_perfil(
        request.user, 'insumos.imprimir_checklists', 'admin', 'gestor', 'operador'
    ):
        raise PermissionDenied

    itens = list(
        checklist.itens
        .select_related('insumo__categoria')
        .filter(quantidade_enviada__gt=0)
        .order_by('insumo__categoria__nome', 'insumo__descricao')
    )
    equipamentos = list(
        checklist.equipamentos_utilizados
        .select_related('equipamento__produto')
        .order_by(
            'equipamento__produto__categoria',
            'equipamento__produto__descricao',
            'equipamento__patrimonio',
        )
    )
    equipamentos_quantitativos = list(
        checklist.equipamentos_quantitativos.order_by('categoria')
    )
    equipamentos_por_categoria = defaultdict(list)
    for item in equipamentos:
        categoria = (
            item.equipamento.produto.categoria
            if item.equipamento.produto_id
            else 'Equipamentos'
        )
        equipamentos_por_categoria[categoria].append(item)

    grupos_declaracao = defaultdict(float)
    for item in itens:
        categoria = (
            item.insumo.categoria.nome
            if item.insumo.categoria_id
            else 'Insumos'
        )
        grupos_declaracao[categoria] += float(item.quantidade_enviada)
    categorias_quantitativas = {item.categoria for item in equipamentos_quantitativos}
    for item in equipamentos_quantitativos:
        grupos_declaracao[item.categoria] += item.quantidade_enviada
    for categoria, lista in equipamentos_por_categoria.items():
        if categoria not in categorias_quantitativas:
            grupos_declaracao[categoria] += len(lista)

    linhas_por_categoria = defaultdict(list)
    for item in itens:
        categoria = (
            item.insumo.categoria.nome
            if item.insumo.categoria_id
            else 'INSUMOS'
        )
        linhas_por_categoria[categoria].append({
            'descricao': item.insumo.descricao,
            'quantidade_enviada': item.quantidade_enviada,
            'unidade': item.insumo.unidade_medida,
            'quantidade_retornada': (
                item.quantidade_retornada
                if item.status_retorno == 'CONFERIDO'
                else None
            ),
            'retorno_informado': item.status_retorno == 'CONFERIDO',
        })

    equipamentos_agrupados = defaultdict(lambda: {
        'quantidade_enviada': 0,
        'quantidade_retornada': 0,
    })
    for registro in equipamentos_quantitativos:
        linhas_por_categoria[registro.categoria].append({
            'descricao': registro.get_categoria_display(),
            'quantidade_enviada': registro.quantidade_enviada,
            'unidade': 'UN',
            'quantidade_retornada': (
                registro.quantidade_retornada
                if registro.status_retorno == ChecklistEquipamentoQuantidade.StatusRetorno.CONFERIDO
                else None
            ),
            'retorno_informado': (
                registro.status_retorno == ChecklistEquipamentoQuantidade.StatusRetorno.CONFERIDO
            ),
        })
    for item in equipamentos:
        produto = item.equipamento.produto
        categoria = (
            produto.get_categoria_display()
            if produto
            else 'EQUIPAMENTOS'
        )
        descricao = produto.descricao if produto else 'Equipamento'
        chave = (categoria, descricao)
        equipamentos_agrupados[chave]['quantidade_enviada'] += 1
        if item.status_retorno == 'RETORNADO':
            equipamentos_agrupados[chave]['quantidade_retornada'] += 1

    for (categoria, descricao), quantidades in equipamentos_agrupados.items():
        if categoria in categorias_quantitativas:
            continue
        linhas_por_categoria[categoria].append({
            'descricao': descricao,
            'quantidade_enviada': quantidades['quantidade_enviada'],
            'unidade': '',
            'quantidade_retornada': (
                quantidades['quantidade_retornada']
                if quantidades['quantidade_retornada']
                else None
            ),
            'retorno_informado': bool(quantidades['quantidade_retornada']),
        })

    grupos_checklist = [
        {'categoria': categoria, 'linhas': linhas}
        for categoria, linhas in linhas_por_categoria.items()
    ]

    if checklist.declaracao_quantidades:
        rotulos_declaracao = [
            ('departamento_pessoal', 'DEPARTAMENTO PESSOAL'),
            ('fios_cabos', 'FIOS E CABOS'),
            ('coletor_dados', 'COLETOR DE DADOS'),
            ('impressora', 'IMPRESSORA'),
            ('escada', 'ESCADA'),
            ('balanca', 'BALANÇA'),
            ('extensor_rede_carrinho', 'EXTENSOR DE REDE / CARRINHO'),
        ]
        grupos_declaracao = [
            (rotulo, checklist.declaracao_quantidades.get(chave, 0))
            for chave, rotulo in rotulos_declaracao
        ]
    else:
        grupos_declaracao = sorted(grupos_declaracao.items())

    dados_declaracao = {
        'cliente': checklist.inventario.cliente.sigla,
        'loja': str(checklist.inventario.loja),
        'data': checklist.inventario.data_inicio.strftime('%d/%m/%Y'),
        'endereco': checklist.inventario.endereco or '',
        'bairro': checklist.inventario.bairro or '',
        'cidade': checklist.inventario.cidade or '',
        'horario_entrega': (
            checklist.inventario.horario_ponto.strftime('%H:%M')
            if checklist.inventario.horario_ponto else ''
        ),
        'horario_inicio': (
            checklist.inventario.horario_inicio.strftime('%H:%M')
            if checklist.inventario.horario_inicio else ''
        ),
        'ponto_encontro': checklist.inventario.ponto_encontro or '',
        'transporte': checklist.transporte or '',
    }
    dados_declaracao.update(checklist.declaracao_dados or {})

    return render(
        request,
        'insumos/checklist_impressao.html',
        {
            'checklist': checklist,
            'itens': itens,
            'equipamentos': equipamentos,
            'equipamentos_por_categoria': dict(equipamentos_por_categoria),
            'equipamentos_quantitativos': equipamentos_quantitativos,
            'grupos_declaracao': grupos_declaracao,
            'dados_declaracao': dados_declaracao,
            'grupos_checklist': grupos_checklist,
        },
    )

@login_required
def exportar_checklist_modelo(request, pk):
    checklist = get_object_or_404(
        InsumosTenantPolicy.checklists(
            request.user,
            ChecklistDiario.objects.select_related(
                'inventario__cliente',
                'inventario__base',
                'inventario__base__empresa',
            ),
            action=InsumosTenantPolicy.EXPORT,
        ),
        pk=pk,
    )
    if not _permissao_ou_perfil(
        request.user, 'insumos.imprimir_checklists', 'admin', 'gestor', 'operador'
    ):
        raise PermissionDenied

    modelo = (
        Path(settings.BASE_DIR) /
        'insumos' /
        'templates_xlsx' /
        'checklist_declaracao_modelo.xlsx'
    )
    workbook = openpyxl.load_workbook(modelo)
    planilha_checklist = workbook['Check - List']
    planilha_declaracao = workbook['Declaração']

    for planilha in list(workbook.worksheets):
        if planilha not in (planilha_checklist, planilha_declaracao):
            workbook.remove(planilha)
    workbook._sheets = [planilha_declaracao, planilha_checklist]
    workbook.active = 0

    inventario = checklist.inventario
    data_formatada = inventario.data_inicio.strftime('%d/%m/%Y')
    cliente = inventario.cliente.sigla
    loja = f'Loja {inventario.loja}'

    planilha_checklist['C3'] = cliente
    planilha_checklist['E3'] = loja
    planilha_checklist['G3'] = data_formatada
    planilha_checklist['C5'] = inventario.endereco or ''
    planilha_checklist['C7'] = inventario.bairro or ''
    planilha_checklist['G7'] = inventario.cidade or ''
    planilha_checklist['E76'] = checklist.quantidade_volumes

    def chave_descricao(valor):
        texto = unicodedata.normalize('NFKD', str(valor or ''))
        return ''.join(
            caractere for caractere in texto
            if not unicodedata.combining(caractere)
        ).strip().casefold()

    quantidades_por_descricao = defaultdict(Decimal)
    for item in checklist.itens.select_related('insumo'):
        quantidades_por_descricao[
            chave_descricao(item.insumo.descricao)
        ] += item.quantidade_enviada

    equipamentos_por_categoria = defaultdict(int)
    categorias_quantitativas = set()
    for registro in checklist.equipamentos_quantitativos.all():
        chave = chave_descricao(registro.categoria)
        equipamentos_por_categoria[chave] = registro.quantidade_enviada
        categorias_quantitativas.add(chave)
    for item in checklist.equipamentos_utilizados.select_related(
        'equipamento__produto'
    ):
        categoria = (
            item.equipamento.produto.categoria
            if item.equipamento.produto_id
            else 'Equipamentos'
        )
        chave_categoria = chave_descricao(categoria)
        if chave_categoria not in categorias_quantitativas:
            equipamentos_por_categoria[chave_categoria] += 1

    linha_equipamento = {
        'routers': 38,
        'roteadores': 38,
        'coletores': 51,
        'notebooks': 61,
        'impressoras': 63,
    }
    for linha in range(11, 75):
        descricao = planilha_checklist.cell(linha, 3).value
        quantidade = quantidades_por_descricao.get(chave_descricao(descricao), 0)
        planilha_checklist.cell(linha, 5).value = quantidade or ''
    for categoria, linha in linha_equipamento.items():
        quantidade = equipamentos_por_categoria.get(categoria, 0)
        if quantidade:
            planilha_checklist.cell(linha, 5).value = quantidade

    dados_declaracao = {
        'cliente': cliente,
        'loja': loja,
        'data': data_formatada,
        'endereco': inventario.endereco or '',
        'bairro': inventario.bairro or '',
        'cidade': inventario.cidade or '',
        'horario_entrega': (
            inventario.horario_ponto.strftime('%H:%M')
            if inventario.horario_ponto else ''
        ),
        'horario_inicio': (
            inventario.horario_inicio.strftime('%H:%M')
            if inventario.horario_inicio else ''
        ),
        'ponto_encontro': inventario.ponto_encontro or '',
        'transporte': checklist.transporte or '',
    }
    dados_declaracao.update(checklist.declaracao_dados or {})
    planilha_declaracao['C4'] = dados_declaracao['cliente']
    planilha_declaracao['E4'] = dados_declaracao['loja']
    planilha_declaracao['G4'] = dados_declaracao['data']
    planilha_declaracao['C6'] = dados_declaracao['endereco']
    planilha_declaracao['C8'] = dados_declaracao['bairro']
    planilha_declaracao['F8'] = dados_declaracao['cidade']
    planilha_declaracao['C10'] = dados_declaracao['horario_entrega']
    planilha_declaracao['G10'] = dados_declaracao['horario_inicio']
    planilha_declaracao['D12'] = dados_declaracao['ponto_encontro']
    planilha_declaracao['D14'] = dados_declaracao['transporte']

    grupos_declaracao = {
        27: Decimal('0'),
        29: Decimal('0'),
        31: Decimal(equipamentos_por_categoria.get('coletores', 0)),
        33: Decimal(equipamentos_por_categoria.get('impressoras', 0)),
        35: quantidades_por_descricao.get(chave_descricao('Escada'), Decimal('0')),
        37: quantidades_por_descricao.get(chave_descricao('Balança'), Decimal('0')),
        39: quantidades_por_descricao.get(
            chave_descricao('Extensor de Rede / Carrinho'),
            Decimal('0'),
        ),
    }
    for item in checklist.itens.select_related('insumo__categoria'):
        categoria = chave_descricao(
            item.insumo.categoria.nome
            if item.insumo.categoria_id else ''
        )
        if categoria == chave_descricao('Departamento Pessoal'):
            grupos_declaracao[27] += item.quantidade_enviada
        elif categoria == chave_descricao('Fios e Cabos'):
            grupos_declaracao[29] += item.quantidade_enviada

    if checklist.declaracao_quantidades:
        chaves_por_linha = {
            27: 'departamento_pessoal',
            29: 'fios_cabos',
            31: 'coletor_dados',
            33: 'impressora',
            35: 'escada',
            37: 'balanca',
            39: 'extensor_rede_carrinho',
        }
        grupos_declaracao = {
            linha: Decimal(str(
                checklist.declaracao_quantidades.get(chave, 0)
            ))
            for linha, chave in chaves_por_linha.items()
        }

    for linha, quantidade in grupos_declaracao.items():
        planilha_declaracao.cell(linha, 6).value = quantidade or ''
    planilha_declaracao['F41'] = checklist.quantidade_volumes

    arquivo = BytesIO()
    workbook.save(arquivo)
    arquivo.seek(0)
    response = HttpResponse(
        arquivo.getvalue(),
        content_type=(
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        ),
    )
    response['Content-Disposition'] = (
        f'attachment; filename="checklist_{checklist.pk}_modelo_oficial.xlsx"'
    )
    return response

@login_required
def editar_itens_checklist(request, pk):
    checklist = get_object_or_404(
        InsumosTenantPolicy.checklists(
            request.user,
            ChecklistDiario.objects.select_related('inventario__base__empresa'),
            action=InsumosTenantPolicy.EDIT,
        ),
        pk=pk,
    )

    # Verifica permissão
    if not (
        _permissao_ou_perfil(
            request.user, 'insumos.preencher_checklists', 'admin', 'gestor'
        )
        or checklist.responsavel_id == request.user.pk
    ):
        raise PermissionDenied

    if checklist.status == 'FINALIZADO':
        messages.warning(request, 'Este checklist já está finalizado.')
        return redirect('insumos:lista_checklists')

    if request.method == 'POST':
        for item in checklist.itens.select_related('insumo'):
            retornada = request.POST.get(f'retornada_{item.id}', '').strip()

            try:
                if retornada == '':
                    continue

                ChecklistService.atualizar_retorno_item(
                    item=item,
                    retornada=retornada,
                )
            except ValueError as e:
                messages.error(request, f'Erro no item "{item.insumo.descricao}": {str(e)}')
                return redirect('insumos:editar_itens_checklist', pk=checklist.id)

        messages.success(request, 'Itens do checklist atualizados com sucesso!')
        return redirect('insumos:checklist_detail', pk=checklist.id)

    context = {
        'checklist': checklist,
        'itens': checklist.itens.select_related('insumo'),
    }
    return render(request, 'insumos/editar_itens_checklist.html', context)

@login_required
def ultimo_checklist_por_loja(request):
    if not _permissao_ou_perfil(
        request.user, 'insumos.preencher_checklists', 'admin', 'gestor'
    ):
        raise PermissionDenied
    inventario_id = request.GET.get('inventario')
    if not inventario_id:
        return JsonResponse({'error': 'Inventário não informado'}, status=400)

    inventario = get_object_or_404(
        InsumosTenantPolicy.queryset(
            Inventario.objects.select_related('cliente', 'base', 'base__empresa'),
            request.user,
            base_field='base',
            resource=InsumosTenantPolicy.CHECKLISTS,
            action=InsumosTenantPolicy.CREATE,
        ),
        pk=inventario_id,
    )

    anteriores = InsumosTenantPolicy.checklists(
        request.user,
        ChecklistDiario.objects.filter(
            inventario__cliente_id=inventario.cliente_id,
            inventario__loja__iexact=inventario.loja,
            inventario__base_id=inventario.base_id,
            inventario__data_inicio__lt=inventario.data_inicio,
            status__in=['FINALIZADO', 'EM_EXECUCAO'],
        ).exclude(inventario_id=inventario.id).select_related('inventario'),
    )

    # Usa o preenchimento imediatamente anterior, mesmo que o retorno ainda esteja em execução.
    ultimo = anteriores.order_by('-inventario__data_inicio', '-data_inicio').first()

    if not ultimo:
        return JsonResponse({'dados': None})

    # Monta resposta
    data = {
        'checklist_id': ultimo.id,
        'inventario_id': ultimo.inventario_id,
        'data': ultimo.data_inicio.strftime('%d/%m/%Y %H:%M'),
        'status': ultimo.status,
        'insumos': [],
        'equipamentos': [],
        'tags': []
    }

    # Insumos
    for item in ultimo.itens.select_related('insumo'):
        data['insumos'].append({
            'insumo_id': item.insumo.id,
            'enviada': float(item.quantidade_enviada),
            'utilizada': float(item.quantidade_utilizada or 0),
            'retornada': float(item.quantidade_retornada or 0),
            'perdida': float(item.quantidade_perdida or 0),
        })

    # Equipamentos físicos nunca são pré-selecionados. A reutilização do
    # checklist anterior fica restrita aos insumos, conforme o fluxo operacional.

    # Tags (LoteTag) - se houver
    for tag in ultimo.lotes_tags_movimentados.select_related('lote', 'rolo'):
        if not tag.rolo or tag.rolo.status not in ['DISPONIVEL', 'EM_USO']:
            continue
        if tag.lote.base_id != inventario.base_id:
            continue
        data['tags'].append({
            'lote_id': tag.lote.id,
            'rolo_id': tag.rolo_id,
            'inicial_sugerido': tag.rolo.numero_atual,
        })

    return JsonResponse({'dados': data})

@login_required
def editar_checklist(request, pk):
    checklist = get_object_or_404(
        InsumosTenantPolicy.checklists(
            request.user,
            ChecklistDiario.objects.select_related(
                'inventario__base__empresa', 'inventario__cliente'
            ),
            action=InsumosTenantPolicy.EDIT,
        ),
        pk=pk,
    )
    perfil = request.user.perfil

    if not (
        _permissao_ou_perfil(
            request.user, 'insumos.preencher_checklists', 'admin', 'gestor'
        )
        or checklist.responsavel_id == request.user.pk
    ):
        raise PermissionDenied

    if checklist.status == 'FINALIZADO':
        messages.warning(request, 'Checklist já finalizado, não pode ser editado.')
        return redirect('insumos:checklist_detail', pk=checklist.pk)

    if request.method == 'POST':
        try:
            with transaction.atomic():
                campos_declaracao = {
                    'departamento_pessoal': 'declaracao_departamento_pessoal',
                    'fios_cabos': 'declaracao_fios_cabos',
                    'coletor_dados': 'declaracao_coletor_dados',
                    'impressora': 'declaracao_impressora',
                    'escada': 'declaracao_escada',
                    'balanca': 'declaracao_balanca',
                    'extensor_rede_carrinho': 'declaracao_extensor_rede_carrinho',
                }
                declaracao_enviada = any(
                    nome_post in request.POST
                    for nome_post in campos_declaracao.values()
                )
                if declaracao_enviada:
                    declaracao_quantidades = {}
                    for chave, nome_post in campos_declaracao.items():
                        try:
                            quantidade = int(
                                request.POST.get(nome_post, '0') or '0'
                            )
                        except (TypeError, ValueError) as exc:
                            raise ValueError(
                                'As quantidades da declaração devem ser números inteiros.'
                            ) from exc
                        if quantidade < 0:
                            raise ValueError(
                                'As quantidades da declaração não podem ser negativas.'
                            )
                        declaracao_quantidades[chave] = quantidade
                else:
                    declaracao_quantidades = checklist.declaracao_quantidades
                try:
                    quantidade_volumes = int(
                        request.POST.get(
                            'quantidade_volumes',
                            checklist.quantidade_volumes,
                        )
                    )
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        'Informe uma quantidade de volumes válida.'
                    ) from exc
                if quantidade_volumes <= 0 or quantidade_volumes > 9999:
                    raise ValueError(
                        'Informe uma quantidade de volumes entre 1 e 9999.'
                    )
                checklist.quantidade_volumes = quantidade_volumes
                checklist.declaracao_quantidades = declaracao_quantidades
                checklist.transporte = request.POST.get(
                    'transporte',
                    checklist.transporte,
                ).strip()
                checklist.observacao = request.POST.get(
                    'observacao',
                    checklist.observacao,
                ).strip()
                inventario = checklist.inventario
                dados_atuais = checklist.declaracao_dados or {}

                def valor_declaracao(nome_post, chave, padrao=''):
                    return request.POST.get(
                        nome_post,
                        dados_atuais.get(chave, padrao),
                    ).strip()

                checklist.declaracao_dados = {
                    'cliente': valor_declaracao(
                        'declaracao_cliente', 'cliente', inventario.cliente.sigla
                    ),
                    'loja': valor_declaracao(
                        'declaracao_loja', 'loja', str(inventario.loja)
                    ),
                    'data': valor_declaracao(
                        'declaracao_data', 'data',
                        inventario.data_inicio.strftime('%d/%m/%Y')
                    ),
                    'endereco': valor_declaracao(
                        'declaracao_endereco', 'endereco', inventario.endereco or ''
                    ),
                    'bairro': valor_declaracao(
                        'declaracao_bairro', 'bairro', inventario.bairro or ''
                    ),
                    'cidade': valor_declaracao(
                        'declaracao_cidade', 'cidade', inventario.cidade or ''
                    ),
                    'horario_entrega': valor_declaracao(
                        'horario_ponto', 'horario_entrega',
                        inventario.horario_ponto.strftime('%H:%M')
                        if inventario.horario_ponto else ''
                    ),
                    'horario_inicio': valor_declaracao(
                        'horario_inicio', 'horario_inicio',
                        inventario.horario_inicio.strftime('%H:%M')
                        if inventario.horario_inicio else ''
                    ),
                    'ponto_encontro': valor_declaracao(
                        'ponto_encontro', 'ponto_encontro',
                        inventario.ponto_encontro or ''
                    ),
                    'transporte': checklist.transporte,
                }
                checklist.save(update_fields=[
                    'quantidade_volumes',
                    'declaracao_quantidades',
                    'declaracao_dados',
                    'transporte',
                    'observacao',
                ])

                def ler_horario(nome):
                    if nome not in request.POST:
                        return getattr(inventario, nome)
                    valor = request.POST.get(nome, '').strip()
                    if not valor:
                        return None
                    try:
                        return datetime.strptime(valor, '%H:%M').time()
                    except ValueError as exc:
                        raise ValueError(
                            f'Informe um horário válido para {nome.replace("_", " ")}.'
                        ) from exc

                inventario.ponto_encontro = request.POST.get(
                    'ponto_encontro', inventario.ponto_encontro or ''
                ).strip()
                inventario.horario_ponto = ler_horario('horario_ponto')
                inventario.horario_inicio = ler_horario('horario_inicio')
                inventario.save(update_fields=[
                    'ponto_encontro',
                    'horario_ponto',
                    'horario_inicio',
                ])

                # Atualizar insumos (quantidades utilizada, retornada, perdida)
                for item in checklist.itens.select_related('insumo'):
                    utilizada = request.POST.get(f'insumo_{item.insumo.id}_utilizada', 0)
                    retornada = request.POST.get(f'insumo_{item.insumo.id}_retornada', 0)
                    perdida = request.POST.get(f'insumo_{item.insumo.id}_perdida', 0)
                    # Atualiza o item
                    item.quantidade_utilizada = Decimal(utilizada or 0)
                    item.quantidade_retornada = Decimal(retornada or 0)
                    item.quantidade_perdida = Decimal(perdida or 0)
                    item.save(update_fields=['quantidade_utilizada', 'quantidade_retornada', 'quantidade_perdida'])

                # Atualizar equipamentos (tag_volta = retorno confirmado)
                for eq in checklist.equipamentos_utilizados.all():
                    # Identifica a categoria para buscar o campo de retorno
                    categoria = eq.equipamento.produto.categoria.lower()
                    retorno = request.POST.get(f'retorno_equip_{categoria}', '')
                    if retorno:
                        eq.tag_volta = retorno
                        eq.save(update_fields=['tag_volta'])

                messages.success(request, 'Checklist atualizado com sucesso!')
                return redirect('insumos:checklist_detail', pk=checklist.pk)

        except Exception as e:
            messages.error(request, f'Erro ao atualizar: {str(e)}')


    # Prepara listas de equipamentos (como na view de criação)
    from estoque.models import Equipamento
    from insumos.models import Insumo

    equipamentos = secure_queryset(
        Equipamento.objects.filter(
            status='ATIVO', finalidade=Equipamento.Finalidade.OPERACIONAL
        ),
        request.user,
        resource=InsumosTenantPolicy.CHECKLISTS,
        action=InsumosTenantPolicy.EDIT,
    )
    lotes_tags = InsumosTenantPolicy.queryset(
        RoloTag.objects.filter(
            status__in=['DISPONIVEL', 'EM_USO'],
            lote__ativo=True,
        ).select_related('lote', 'lote__base'),
        request.user,
        base_field='lote__base',
        resource=InsumosTenantPolicy.CHECKLISTS,
        action=InsumosTenantPolicy.EDIT,
    )

    # Obtém itens do checklist para pré-preencher
    itens_checklist = []

    # Insumos já existentes no checklist
    insumos_do_checklist = checklist.itens.select_related('insumo')

    context = {
        'checklist': checklist,
        'categorias_checklist': ChecklistCatalogService.context(
            checklist.inventario.base.__class__.objects.filter(pk=checklist.inventario.base_id),
            equipamentos.filter(regional_id=checklist.inventario.base_id),
        ),
        'inventarios': [checklist.inventario],  # apenas o inventário atual
        'insumos': insumos_do_checklist,  # insumos já adicionados
        'lotes_tags': lotes_tags,
        'lotes_tags_selecionados': checklist.lotes_tags_movimentados.select_related('lote'),
        'url_name': 'editar_checklist',
        'editando': True,  # flag para indicar que é edição
        'equipamentos_selecionados': checklist.equipamentos_utilizados.all(),
    }
    return render(request, 'estoque/checklist.html', context)

@login_required
@role_required('admin', 'gestor')
def ajustar_estoque_insumo(request):

    if request.method != 'POST':
        return redirect('insumos:estoque_insumos')

    base_id = request.POST.get('base_id')
    insumo_id = request.POST.get('insumo_id')
    saldo_real = request.POST.get('saldo_real')
    motivo = request.POST.get('motivo')
    senha = request.POST.get('senha')

    if not request.user.check_password(senha):
        messages.error(request, 'Senha inválida. Ajuste não realizado.')
        return redirect('insumos:estoque_insumos')

    if not motivo:
        messages.error(request, 'Informe o motivo do ajuste.')
        return redirect('insumos:estoque_insumos')

    try:
        saldo_real = Decimal(saldo_real)
    except:
        messages.error(request, 'Saldo informado inválido.')
        return redirect('insumos:estoque_insumos')

    base = get_object_or_404(
        InsumosTenantPolicy.bases(
            request.user,
            resource=InsumosTenantPolicy.SUPPLIES,
            action=InsumosTenantPolicy.MOVE,
        ),
        id=base_id,
    )
    insumo = get_object_or_404(Insumo, id=insumo_id)
    saldo_anterior = MovimentacaoService.saldo(base, insumo)

    MovimentacaoService.ajuste(
        base=base,
        insumo=insumo,
        saldo_real=saldo_real,
        usuario=request.user,
        observacao=motivo,
    )

    admins = User.objects.filter(
        Q(perfil__empresa=base.empresa)
        | Q(perfil__empresas_acesso_adicional=base.empresa)
        | Q(is_superuser=True),
        perfil__role='admin',
        is_active=True,
    ).distinct()
    if admins.exists():
        comunicado = Comunicado.objects.create(
            titulo='Ajuste de estoque de insumo',
            mensagem=(
                f'O estoque do insumo {insumo.descricao} foi ajustado.\n\n'
                f'Base: {base.nome}\n'
                f'Saldo anterior: {saldo_anterior}\n'
                f'Saldo ajustado: {saldo_real}\n'
                f'Motivo: {motivo}\n'
                f'Usuário: {request.user.get_username()}'
            ),
            tipo='OPERACIONAL',
            criado_por=request.user,
            enviar_para_todos=False,
            permitir_limpar=False,
        )
        comunicado.usuarios.set(admins)

    messages.success(
        request,
        f'Estoque de {insumo.descricao} ajustado com sucesso.'
    )

    return redirect('insumos:estoque_insumos')
