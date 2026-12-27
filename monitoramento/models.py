import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone


sha256_validator = RegexValidator(
    regex=r'^[0-9a-f]{64}$',
    message='Informe uma impressão SHA-256 hexadecimal em minúsculas.',
)


class AgenteNotebook(models.Model):
    empresa = models.ForeignKey(
        'estoque.Empresa', on_delete=models.PROTECT,
        related_name='agentes_monitoramento',
    )
    equipamento = models.OneToOneField(
        'estoque.Equipamento', on_delete=models.PROTECT,
        related_name='agente_monitoramento', null=True, blank=True,
    )
    numero_serie_snapshot = models.CharField(max_length=100)
    chave_hash = models.CharField(
        max_length=64, unique=True, validators=[sha256_validator],
    )
    credencial_prefixo = models.CharField(max_length=12, blank=True)
    ativo = models.BooleanField(default=True, db_index=True)
    versao_agente = models.CharField(max_length=40, blank=True)
    ultimo_contato = models.DateTimeField(null=True, blank=True, db_index=True)
    credencial_emitida_em = models.DateTimeField(auto_now_add=True)
    revogado_em = models.DateTimeField(null=True, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('empresa_id', 'numero_serie_snapshot')
        indexes = [
            models.Index(
                fields=('empresa', 'ativo', 'ultimo_contato'),
                name='mon_agente_emp_contato_idx',
            ),
        ]

        permissions = [
            ('gerenciar_agentes', 'Pode gerenciar agentes de monitoramento'),
            ('gerenciar_credenciais', 'Pode emitir e revogar credenciais de agentes'),
        ]

    def clean(self):
        super().clean()
        errors = {}
        self.numero_serie_snapshot = (
            self.numero_serie_snapshot or ''
        ).strip().upper()
        self.chave_hash = (self.chave_hash or '').strip().lower()
        if self.equipamento_id:
            equipamento = self.equipamento
            if self.empresa_id and equipamento.regional.empresa_id != self.empresa_id:
                errors['empresa'] = 'A empresa deve ser a empresa atual do equipamento.'
            serie = (equipamento.numero_serie or '').strip().upper()
            if not serie or serie != self.numero_serie_snapshot:
                errors['numero_serie_snapshot'] = (
                    'O S/N deve corresponder ao equipamento vinculado.'
                )
            if self.ativo and equipamento.status in {'BAIXA', 'INATIVO'}:
                errors['ativo'] = 'Equipamentos baixados ou inativos não podem ter agente ativo.'
        if self.ativo and self.revogado_em:
            errors['revogado_em'] = 'Uma credencial ativa não pode estar revogada.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.numero_serie_snapshot = (
            self.numero_serie_snapshot or ''
        ).strip().upper()
        self.chave_hash = (self.chave_hash or '').strip().lower()
        super().save(*args, **kwargs)

    def revogar(self, *, momento=None):
        self.ativo = False
        self.revogado_em = momento or timezone.now()
        self.save(update_fields=('ativo', 'revogado_em', 'atualizado_em'))

    def __str__(self):
        return f'{self.numero_serie_snapshot} — {self.empresa}'


class IdentidadeOperacaoMonitorada(models.Model):
    class Fonte(models.TextChoices):
        REFERENCIA_OXXO = 'REFERENCIA_OXXO', 'Referência independente da OXXO'
        PLANEJAMENTO = 'PLANEJAMENTO', 'Planejamento'
        MANUAL = 'MANUAL', 'Vínculo manual'

    inventario = models.OneToOneField(
        'insumos.Inventario', on_delete=models.PROTECT,
        related_name='identidade_monitoramento',
    )
    empresa = models.ForeignKey(
        'estoque.Empresa', on_delete=models.PROTECT,
        related_name='identidades_monitoramento',
    )
    cliente = models.ForeignKey(
        'insumos.Cliente', on_delete=models.PROTECT,
        related_name='identidades_monitoramento',
    )
    loja = models.CharField(max_length=50)
    data_operacional = models.DateField()
    tipo = models.CharField(max_length=20)
    sequencia_oxxo = models.CharField(max_length=50, blank=True)
    fonte = models.CharField(max_length=30, choices=Fonte.choices)
    confirmada = models.BooleanField(default=False)
    vinculada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.PROTECT,
        related_name='identidades_monitoramento_vinculadas',
    )
    criada_em = models.DateTimeField(auto_now_add=True)
    atualizada_em = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=('empresa', 'cliente', 'loja', 'data_operacional', 'tipo'),
                name='mon_identidade_busca_idx',
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=(
                    'empresa', 'cliente', 'loja', 'data_operacional',
                    'tipo', 'sequencia_oxxo',
                ),
                condition=~Q(sequencia_oxxo=''),
                name='mon_identidade_seq_unica',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        self.loja = (self.loja or '').strip()
        self.tipo = (self.tipo or '').strip()
        self.sequencia_oxxo = (self.sequencia_oxxo or '').strip()
        if self.inventario_id:
            inventario = self.inventario
            expected = {
                'empresa': inventario.base.empresa_id,
                'cliente': inventario.cliente_id,
                'loja': inventario.loja,
                'data_operacional': inventario.data_inicio,
                'tipo': inventario.tipo or '',
            }
            current = {
                'empresa': self.empresa_id,
                'cliente': self.cliente_id,
                'loja': self.loja,
                'data_operacional': self.data_operacional,
                'tipo': self.tipo,
            }
            for field, value in expected.items():
                if current[field] != value:
                    errors[field] = 'O valor deve preservar a identidade do inventário.'
        if self.confirmada and not self.sequencia_oxxo:
            errors['sequencia_oxxo'] = (
                'Uma identidade confirmada exige a sequência oficial da OXXO.'
            )
        if self.fonte == self.Fonte.MANUAL and not self.vinculada_por_id:
            errors['vinculada_por'] = 'Informe o responsável pelo vínculo manual.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.loja = (self.loja or '').strip()
        self.tipo = (self.tipo or '').strip()
        self.sequencia_oxxo = (self.sequencia_oxxo or '').strip()
        super().save(*args, **kwargs)

    def __str__(self):
        sequencia = self.sequencia_oxxo or 'sequência pendente'
        return f'{self.cliente.sigla} {self.loja} — {sequencia}'


class CicloMonitoramento(models.Model):
    inventario = models.ForeignKey(
        'insumos.Inventario', on_delete=models.PROTECT,
        related_name='ciclos_monitoramento',
    )
    empresa = models.ForeignKey(
        'estoque.Empresa', on_delete=models.PROTECT,
        related_name='ciclos_monitoramento',
    )
    numero = models.PositiveIntegerField()
    aberto_em = models.DateTimeField(null=True, blank=True)
    reaberto_em = models.DateTimeField(null=True, blank=True)
    finalizado_em = models.DateTimeField(null=True, blank=True)
    envio_original_confirmado = models.BooleanField(default=False)
    envio_original_confirmado_em = models.DateTimeField(null=True, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('inventario_id', 'numero')
        constraints = [
            models.UniqueConstraint(
                fields=('inventario', 'numero'),
                name='mon_ciclo_inventario_unico',
            ),
            models.CheckConstraint(
                condition=Q(numero__gte=1),
                name='mon_ciclo_numero_positivo',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.inventario_id and self.empresa_id:
            if self.inventario.base.empresa_id != self.empresa_id:
                errors['empresa'] = 'A empresa deve ser a empresa da operação.'
        if self.envio_original_confirmado and not self.envio_original_confirmado_em:
            errors['envio_original_confirmado_em'] = (
                'Registre quando o envio original foi confirmado.'
            )
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'{self.inventario} — ciclo {self.numero}'


class EventoMonitoramento(models.Model):
    class Tipo(models.TextChoices):
        LEITURA = 'LEITURA', 'Leitura operacional'
        EVENTO = 'EVENTO', 'Mudança operacional'
        HEARTBEAT = 'HEARTBEAT', 'Contato do agente'

    class Situacao(models.TextChoices):
        PENDENTE = 'PENDENTE', 'Pendente de vínculo ou processamento'
        APLICADO = 'APLICADO', 'Aplicado ao estado atual'
        AMBIGUO = 'AMBIGUO', 'Agenda ambígua'
        REJEITADO = 'REJEITADO', 'Rejeitado permanentemente'
        QUARENTENA = 'QUARENTENA', 'Aguardando análise de segurança'

    evento = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    agente = models.ForeignKey(
        AgenteNotebook, on_delete=models.PROTECT, related_name='eventos',
    )
    empresa = models.ForeignKey(
        'estoque.Empresa', on_delete=models.PROTECT,
        related_name='eventos_monitoramento',
    )
    inventario = models.ForeignKey(
        'insumos.Inventario', null=True, blank=True, on_delete=models.PROTECT,
        related_name='eventos_monitoramento',
    )
    ciclo = models.ForeignKey(
        CicloMonitoramento, null=True, blank=True, on_delete=models.PROTECT,
        related_name='eventos',
    )
    tipo = models.CharField(max_length=20, choices=Tipo.choices)
    situacao = models.CharField(
        max_length=20, choices=Situacao.choices,
        default=Situacao.PENDENTE, db_index=True,
    )
    motivo = models.CharField(max_length=80, blank=True)
    versao_esquema = models.PositiveSmallIntegerField(default=1)
    ordem_origem = models.PositiveBigIntegerField(null=True, blank=True)
    ciclo_declarado = models.PositiveIntegerField(default=1)
    observado_em = models.DateTimeField()
    recebido_em = models.DateTimeField(auto_now_add=True)
    payload_hash = models.CharField(max_length=64, validators=[sha256_validator])
    payload = models.JSONField(default=dict)
    mudancas = models.JSONField(default=list)
    numero_serie_snapshot = models.CharField(max_length=100)
    patrimonio_snapshot = models.CharField(max_length=100, blank=True)
    base_notebook_snapshot = models.CharField(max_length=100, blank=True)
    loja_snapshot = models.CharField(max_length=50, blank=True)
    data_operacional_snapshot = models.DateField(null=True, blank=True)
    sequencia_oxxo = models.CharField(max_length=50, blank=True)

    class Meta:
        ordering = ('-observado_em', '-pk')
        indexes = [
            models.Index(
                fields=('empresa', '-recebido_em'),
                name='mon_evento_emp_recebido_idx',
            ),
            models.Index(
                fields=('inventario', '-observado_em'),
                name='mon_evento_inv_observado_idx',
            ),
            models.Index(
                fields=('situacao', 'recebido_em'),
                name='mon_evento_situacao_idx',
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=('agente', 'ordem_origem'),
                name='mon_evento_agente_ordem_unica',
            ),
            models.CheckConstraint(
                condition=Q(ordem_origem__isnull=True) | Q(ordem_origem__gte=1),
                name='mon_evento_ordem_positiva',
            ),
            models.CheckConstraint(
                condition=Q(ciclo_declarado__gte=1),
                name='mon_evento_ciclo_positivo',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        self.payload_hash = (self.payload_hash or '').strip().lower()
        self.numero_serie_snapshot = (
            self.numero_serie_snapshot or ''
        ).strip().upper()
        self.sequencia_oxxo = (self.sequencia_oxxo or '').strip()
        if self.agente_id:
            if self.empresa_id and self.agente.empresa_id != self.empresa_id:
                errors['empresa'] = 'A empresa deve ser derivada da credencial do agente.'
            if self.numero_serie_snapshot != self.agente.numero_serie_snapshot:
                errors['numero_serie_snapshot'] = 'O S/N diverge da credencial do agente.'
        if self.inventario_id and self.empresa_id:
            if self.inventario.base.empresa_id != self.empresa_id:
                errors['inventario'] = 'A operação não pertence à empresa do agente.'
        if self.ciclo_id:
            if not self.inventario_id or self.ciclo.inventario_id != self.inventario_id:
                errors['ciclo'] = 'O ciclo deve pertencer ao inventário do evento.'
            if self.empresa_id and self.ciclo.empresa_id != self.empresa_id:
                errors['ciclo'] = 'O ciclo deve pertencer à empresa do evento.'
        if self.tipo != self.Tipo.HEARTBEAT and not self.loja_snapshot:
            errors['loja_snapshot'] = 'Uma leitura operacional exige a loja observada.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('Eventos de monitoramento são imutáveis.')
        self.payload_hash = (self.payload_hash or '').strip().lower()
        self.numero_serie_snapshot = (
            self.numero_serie_snapshot or ''
        ).strip().upper()
        self.sequencia_oxxo = (self.sequencia_oxxo or '').strip()
        super().save(*args, **kwargs)

    @property
    def movimento_painel(self):
        # Exibe só marcos conhecidos. Mensagens livres podem citar a base de origem.
        nomes = ('Status Collect', 'Divergências e Não Contados', 'Ruptura Geral',
                 'Resumo Divergências', 'Resumo Final', 'Finalização', 'Arquivo Final local',
                 'Atualização dos arquivos', 'Envio original')
        alterados = {str(item).split(' → ', 1)[0] for item in self.mudancas or []}
        return ' · '.join([str(self.payload.get('Status Collect') or '')] +
                          [k for k in nomes[1:] if k in alterados])

    @property
    def situacao_atual(self):
        decisao = getattr(self, 'decisao_vinculo', None)
        if decisao is not None and decisao.estado_aplicado:
            return 'Vinculado e aplicado'
        return decisao.get_status_display() if decisao else self.get_situacao_display()

    def __str__(self):
        return f'{self.evento} — {self.get_situacao_display()}'


class DecisaoVinculoEvento(models.Model):
    class Status(models.TextChoices):
        VINCULADO = 'VINCULADO', 'Vinculado'
        PENDENTE_AGENDA = 'PENDENTE_AGENDA', 'Pendente de agenda'
        AMBIGUO = 'AMBIGUO', 'Planejamento ambíguo'
        REJEITADO = 'REJEITADO', 'Rejeitado'
        FORA_DE_ORDEM = 'FORA_DE_ORDEM', 'Preservado fora de ordem'

    evento = models.OneToOneField(
        EventoMonitoramento,
        on_delete=models.PROTECT,
        related_name='decisao_vinculo',
    )
    status = models.CharField(max_length=30, choices=Status.choices, db_index=True)
    inventario = models.ForeignKey(
        'insumos.Inventario',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='decisoes_monitoramento',
    )
    ciclo = models.ForeignKey(
        CicloMonitoramento,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='decisoes_vinculo',
    )
    candidatos = models.JSONField(default=list)
    sequencia_consistente = models.BooleanField(null=True, blank=True)
    referencia_independente = models.BooleanField(default=False)
    motivo = models.CharField(max_length=100, blank=True)
    alertas = models.JSONField(default=list)
    estado_aplicado = models.BooleanField(default=False)
    tentativas = models.PositiveIntegerField(default=1)
    processada_em = models.DateTimeField(auto_now_add=True)
    reprocessada_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=('status', 'processada_em'),
                name='mon_decisao_status_idx',
            ),
        ]
        permissions = [
            ('reprocessar_pendencias', 'Pode reprocessar pendências de monitoramento'),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.inventario_id:
            if self.inventario.base.empresa_id != self.evento.empresa_id:
                from monitoramento.services.politica_emprestimo import par
                inv = self.inventario
                par_id = par(self.evento.empresa_id, getattr(settings, 'MONITORAMENTO_EMPRESTIMO_OXX', None))
                if not (par_id == inv.base.empresa_id and inv.cliente.sigla == 'OXX'
                        and inv.tipo == 'T' and inv.loja == self.evento.loja_snapshot
                        and inv.data_inicio == self.evento.data_operacional_snapshot
                        and 'emprestimo_interempresa' in (self.alertas or [])):
                    errors['inventario'] = 'A operação pertence a outra empresa.'
        if self.ciclo_id:
            if not self.inventario_id or self.ciclo.inventario_id != self.inventario_id:
                errors['ciclo'] = 'O ciclo não pertence à operação vinculada.'
        if self.status == self.Status.VINCULADO and not self.inventario_id:
            errors['inventario'] = 'Uma decisão vinculada exige uma operação.'
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f'{self.evento.evento} — {self.get_status_display()}'


class EstadoOperacaoMonitorada(models.Model):
    class StatusOperacional(models.TextChoices):
        AGUARDANDO = 'AGUARDANDO', 'Aguardando início'
        ABERTO = 'ABERTO', 'Aberto'
        FINALIZADO = 'FINALIZADO', 'Finalizado'
        REABERTO = 'REABERTO', 'Reaberto'
        INDISPONIVEL = 'INDISPONIVEL', 'Leitura indisponível'

    inventario = models.OneToOneField(
        'insumos.Inventario', on_delete=models.PROTECT,
        related_name='estado_monitoramento',
    )
    empresa = models.ForeignKey(
        'estoque.Empresa', on_delete=models.PROTECT,
        related_name='estados_monitoramento',
    )
    agente_atual = models.ForeignKey(
        AgenteNotebook, null=True, blank=True, on_delete=models.PROTECT,
        related_name='operacoes_atuais',
    )
    ultimo_evento_aplicado = models.OneToOneField(
        EventoMonitoramento, null=True, blank=True, on_delete=models.PROTECT,
        related_name='estado_resultante',
    )
    status_operacional = models.CharField(
        max_length=20, choices=StatusOperacional.choices,
        default=StatusOperacional.AGUARDANDO,
    )
    ciclo_atual = models.PositiveIntegerField(default=1)
    primeira_leitura_em = models.DateTimeField(null=True, blank=True)
    ultima_leitura_valida_em = models.DateTimeField(null=True, blank=True)
    ultima_alteracao_em = models.DateTimeField(null=True, blank=True)
    ultima_ordem_origem = models.PositiveBigIntegerField(null=True, blank=True)
    envio_original_confirmado = models.BooleanField(default=False)
    dados_atuais = models.JSONField(default=dict)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=('empresa', 'status_operacional'),
                name='mon_estado_emp_status_idx',
            ),
            models.Index(
                fields=('empresa', '-ultima_leitura_valida_em'),
                name='mon_estado_emp_leitura_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(ciclo_atual__gte=1),
                name='mon_estado_ciclo_positivo',
            ),
        ]
        permissions = [
            ('visualizar_central', 'Pode visualizar a central de monitoramento'),
            ('visualizar_historico', 'Pode visualizar histórico de monitoramento'),
            ('auditar_documentos', 'Pode auditar documentos monitorados'),
            ('gerenciar_configuracoes', 'Pode gerenciar configurações do monitoramento'),
            ('exportar_monitoramento', 'Pode exportar dados de monitoramento'),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.inventario_id and self.empresa_id:
            if self.inventario.base.empresa_id != self.empresa_id:
                errors['empresa'] = 'A empresa deve ser a empresa da operação.'
        if self.agente_atual_id and self.empresa_id:
            if self.agente_atual.empresa_id != self.empresa_id:
                errors['agente_atual'] = 'O agente atual pertence a outra empresa.'
        if self.ultimo_evento_aplicado_id:
            evento = self.ultimo_evento_aplicado
            inventario_evento_id = evento.inventario_id
            decisao = None
            if inventario_evento_id is None:
                try:
                    decisao = evento.decisao_vinculo
                    inventario_evento_id = decisao.inventario_id
                except DecisaoVinculoEvento.DoesNotExist:
                    inventario_evento_id = None
            if inventario_evento_id != self.inventario_id:
                errors['ultimo_evento_aplicado'] = (
                    'O último evento deve pertencer a esta operação.'
                )
            if decisao is None:
                try:
                    decisao = evento.decisao_vinculo
                except DecisaoVinculoEvento.DoesNotExist:
                    decisao = None
            aplicado = (
                decisao.estado_aplicado
                if decisao is not None
                else evento.situacao == EventoMonitoramento.Situacao.APLICADO
            )
            if not aplicado:
                errors['ultimo_evento_aplicado'] = 'O último evento deve estar aplicado.'
        if errors:
            raise ValidationError(errors)

    @property
    def emprestado(self):
        return bool(self.ultimo_evento_aplicado_id and
                    self.ultimo_evento_aplicado.empresa_id != self.empresa_id)

    def _contato_operacao(self):
        if self.emprestado:
            return self.ultimo_evento_aplicado.recebido_em
        return self.agente_atual.ultimo_contato if self.agente_atual_id else None

    def status_comunicacao(self, *, agora=None):
        from monitoramento.services.comunicacao import classificar_comunicacao

        return classificar_comunicacao(
            ultimo_contato=self._contato_operacao(),
            agora=agora,
        )

    def status_exibicao(self, *, agora=None):
        from monitoramento.services.comunicacao import classificar_estado_exibicao

        return classificar_estado_exibicao(
            ultimo_contato=self._contato_operacao(),
            possui_leitura=bool(self.primeira_leitura_em),
            finalizado=self.status_operacional == self.StatusOperacional.FINALIZADO,
            agora=agora,
        )

    def alerta_comunicacao_critico(self, *, agora=None):
        from monitoramento.services.comunicacao import alerta_comunicacao_critico

        return alerta_comunicacao_critico(
            self.status_comunicacao(agora=agora),
            finalizado=self.status_operacional == self.StatusOperacional.FINALIZADO,
        )

    def __str__(self):
        return f'{self.inventario} — {self.get_status_operacional_display()}'


class AuditoriaDocumentalCiclo(models.Model):
    ciclo = models.OneToOneField(
        CicloMonitoramento, on_delete=models.PROTECT,
        related_name='auditoria_documental',
    )
    relatorios_presentes = models.PositiveSmallIntegerField(default=0)
    pastas_presentes = models.PositiveSmallIntegerField(default=0)
    arquivos_finais_presentes = models.PositiveSmallIntegerField(default=0)
    detalhes = models.JSONField(default=dict)
    observado_em = models.DateTimeField()
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(relatorios_presentes__lte=5),
                name='mon_docs_relatorios_maximo',
            ),
            models.CheckConstraint(
                condition=Q(pastas_presentes__lte=6),
                name='mon_docs_pastas_maximo',
            ),
            models.CheckConstraint(
                condition=Q(arquivos_finais_presentes__lte=3),
                name='mon_docs_finais_maximo',
            ),
        ]

    def __str__(self):
        return f'Auditoria documental — {self.ciclo}'


class AuditoriaCredencialAgente(models.Model):
    class Acao(models.TextChoices):
        EMITIDA = 'EMITIDA', 'Emitida'
        ROTACIONADA = 'ROTACIONADA', 'Rotacionada'
        REVOGADA = 'REVOGADA', 'Revogada'
        REVOGADA_TROCA_EMPRESA = (
            'REVOGADA_TROCA_EMPRESA', 'Revogada por troca de empresa'
        )

    agente = models.ForeignKey(
        AgenteNotebook,
        on_delete=models.PROTECT,
        related_name='auditorias_credencial',
    )
    acao = models.CharField(max_length=30, choices=Acao.choices)
    realizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='auditorias_credencial_monitoramento',
    )
    motivo = models.CharField(max_length=200, blank=True)
    metadados = models.JSONField(default=dict)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-criado_em', '-pk')
        indexes = [
            models.Index(
                fields=('agente', '-criado_em'),
                name='mon_audit_cred_agente_idx',
            ),
        ]

    def __str__(self):
        return f'{self.agente} — {self.get_acao_display()}'


class VersaoCentralMonitoramento(models.Model):
    empresa = models.OneToOneField(
        'estoque.Empresa', on_delete=models.CASCADE,
        related_name='versao_central_monitoramento',
    )
    versao = models.PositiveBigIntegerField(default=0)
    atualizado_em = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.empresa} — versão {self.versao}'


class OcorrenciaMonitoramento(models.Model):
    class Status(models.TextChoices):
        ABERTA = 'ABERTA', 'Aberta'
        CIENTE = 'CIENTE', 'Ciente'
        RESOLVIDA = 'RESOLVIDA', 'Resolvida'

    class Severidade(models.TextChoices):
        INFORMATIVA = 'INFORMATIVA', 'Informativa'
        AVISO = 'AVISO', 'Aviso'
        CRITICA = 'CRITICA', 'Crítica'

    empresa = models.ForeignKey(
        'estoque.Empresa', on_delete=models.PROTECT,
        related_name='ocorrencias_monitoramento',
    )
    inventario = models.ForeignKey(
        'insumos.Inventario', null=True, blank=True, on_delete=models.PROTECT,
        related_name='ocorrencias_monitoramento',
    )
    agente = models.ForeignKey(
        AgenteNotebook, null=True, blank=True, on_delete=models.PROTECT,
        related_name='ocorrencias_monitoramento',
    )
    ciclo = models.ForeignKey(
        CicloMonitoramento, null=True, blank=True, on_delete=models.PROTECT,
        related_name='ocorrencias_monitoramento',
    )
    regra = models.CharField(max_length=50, db_index=True)
    entidade_tipo = models.CharField(max_length=30)
    entidade_chave = models.CharField(max_length=100)
    ciclo_referencia = models.PositiveIntegerField(default=0)
    episodio = models.PositiveIntegerField(default=1)
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.ABERTA,
        db_index=True,
    )
    severidade = models.CharField(max_length=15, choices=Severidade.choices)
    titulo = models.CharField(max_length=160)
    evidencia = models.JSONField(default=dict)
    primeira_observacao_em = models.DateTimeField()
    ultima_observacao_em = models.DateTimeField()
    ciente_em = models.DateTimeField(null=True, blank=True)
    ciente_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.PROTECT, related_name='ocorrencias_monitoramento_cientes',
    )
    resolvida_em = models.DateTimeField(null=True, blank=True)
    motivo_resolucao = models.CharField(max_length=160, blank=True)
    criada_em = models.DateTimeField(auto_now_add=True)
    atualizada_em = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-ultima_observacao_em', '-pk')
        permissions = [
            ('cientificar_ocorrencia', 'Pode marcar ciência em ocorrências de monitoramento'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=(
                    'empresa', 'regra', 'entidade_tipo', 'entidade_chave',
                    'ciclo_referencia',
                ),
                condition=Q(status__in=('ABERTA', 'CIENTE')),
                name='mon_ocorrencia_ativa_unica',
            ),
        ]
        indexes = [
            models.Index(
                fields=('empresa', 'status', 'severidade'),
                name='mon_ocorr_emp_status_idx',
            ),
        ]

    def __str__(self):
        return f'{self.titulo} — episódio {self.episodio}'


class HistoricoOcorrenciaMonitoramento(models.Model):
    ocorrencia = models.ForeignKey(
        OcorrenciaMonitoramento, on_delete=models.PROTECT,
        related_name='historico',
    )
    acao = models.CharField(max_length=30)
    severidade = models.CharField(
        max_length=15, choices=OcorrenciaMonitoramento.Severidade.choices,
    )
    evidencia = models.JSONField(default=dict)
    autor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.PROTECT, related_name='historicos_ocorrencia_monitoramento',
    )
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('criado_em', 'pk')

    def __str__(self):
        return f'{self.ocorrencia_id} — {self.acao}'


class InstalacaoPendente(models.Model):
    identidade = models.CharField(max_length=64, primary_key=True)
    serie = models.CharField(max_length=100)
    publica = models.CharField(max_length=564)
    prefixo = models.CharField(max_length=8)
    versao = models.CharField(max_length=40)
    criada = models.DateTimeField(auto_now_add=True)
    contato = models.DateTimeField(db_index=True)
    envelope = models.CharField(max_length=512, blank=True)
    agente = models.OneToOneField(AgenteNotebook, null=True, on_delete=models.CASCADE)

    @property
    def assinatura(self):
        import hashlib
        return hashlib.sha256(self.publica.encode('ascii')).hexdigest()[:16].upper()
