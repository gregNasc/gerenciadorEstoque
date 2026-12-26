from datetime import timedelta
import uuid
from pathlib import Path
from urllib.parse import quote

from django.db import models, transaction
from django.contrib.auth.models import User
from django.db.models import Q
from django.core.exceptions import ValidationError
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from django.core.cache import cache
from django.core.files.storage import storages
from django.core.validators import FileExtensionValidator, RegexValidator
from django.utils.translation import gettext_lazy as _
from django.utils import timezone
from django.utils.text import slugify
from insumos.constants import GruposInsumos


def resolucao_documento_storage():
    return storages['private']

def resolucao_documento_upload_to(instance, filename):
    extensao = Path(filename).suffix.lower()
    return f'documentacao/resolucao/{uuid.uuid4().hex}{extensao}'

def driver_impressora_storage():
    return storages['private']

def driver_impressora_upload_to(instance, filename):
    extensao = Path(filename).suffix.lower()
    return f'documentacao/drivers-impressoras/{uuid.uuid4().hex}{extensao}'


def termo_entrega_custodia_storage():
    return storages['private']


def termo_entrega_custodia_upload_to(instance, filename):
    empresa_id = instance.custodia.empresa_id if instance.custodia_id else 'sem-empresa'
    return f'custodias/{empresa_id}/termos-entrega/{uuid.uuid4().hex}.pdf'


def termo_devolucao_custodia_storage():
    return storages['private']


def termo_devolucao_custodia_upload_to(instance, filename):
    empresa_id = (
        instance.devolucao.custodia.empresa_id
        if instance.devolucao_id else 'sem-empresa'
    )
    return f'custodias/{empresa_id}/termos-devolucao/{uuid.uuid4().hex}.pdf'

DRIVER_IMPRESSORA_EXTENSOES = ['exe', 'msi', 'zip', 'rar', 'cab', 'inf']
DRIVER_IMPRESSORA_TAMANHO_MAXIMO = 500 * 1024 * 1024

def validar_tamanho_driver_impressora(arquivo):
    if arquivo.size > DRIVER_IMPRESSORA_TAMANHO_MAXIMO:
        raise ValidationError(_('O arquivo deve ter no máximo 500 MB.'))

def _url_rastreamento_correios(codigo):
    codigo = (codigo or '').strip()
    if not codigo:
        return ''
    return f'https://rastreamento.correios.com.br/app/index.php?objetos={quote(codigo)}'

# ---------------- BASE ----------------
class Empresa(models.Model):
    nome = models.CharField(max_length=200)
    slug = models.SlugField(max_length=220, unique=True)
    ativa = models.BooleanField(default=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.nome

    @property
    def exige_idioma_espanhol(self):
        """Indica a regra organizacional de idioma da Inventory LATAM."""
        return self.slug == 'inventory-latam'

    def save(self, *args, **kwargs):
        normalized_slug = slugify(self.slug or '')
        if not normalized_slug:
            base_slug = slugify(self.nome) or f'empresa-{uuid.uuid4().hex[:12]}'
            normalized_slug = base_slug[:220]
            suffix = 2
            existing = type(self).objects.exclude(pk=self.pk)
            while existing.filter(slug=normalized_slug).exists():
                marker = f'-{suffix}'
                normalized_slug = f'{base_slug[:220 - len(marker)]}{marker}'
                suffix += 1
        self.slug = normalized_slug
        update_fields = kwargs.get('update_fields')
        if update_fields is not None and 'slug' not in update_fields:
            kwargs['update_fields'] = tuple(update_fields) + ('slug',)
        super().save(*args, **kwargs)

    def has_feature(self, codigo):
        """Retorna o estado efetivo de um módulo para este tenant."""
        from estoque.tenant_features import TenantFeatureService

        return TenantFeatureService.has_feature(self, codigo)

class Modulo(models.Model):
    class Codigo(models.TextChoices):
        ESTOQUE = 'estoque', 'Estoque'
        EQUIPAMENTOS = 'equipamentos', 'Equipamentos'
        SICK = 'sick', 'SICK'
        TRANSFERENCIAS = 'transferencias', 'Transferências'
        EMPRESTIMOS = 'emprestimos', 'Empréstimos'
        INSUMOS = 'insumos', 'Insumos'
        CHECKLIST = 'checklist', 'Checklist'
        CHAMADOS = 'chamados', 'Chamados'
        ORDENS_SERVICO = 'ordens_servico', 'Ordens de serviço'
        CATALOGO = 'catalogo', 'Catálogo'
        TORY = 'tory', 'Tory'
        AUDITORIAS = 'auditorias', 'Auditorias'
        DOCUMENTACAO = 'documentacao', 'Documentação'
        USUARIOS = 'usuarios', 'Usuários'
        CADASTROS = 'cadastros', 'Cadastros'
        MONITORAMENTO = 'monitoramento', 'Monitoramento de Inventários'

    codigo = models.SlugField(
        max_length=40,
        choices=Codigo.choices,
        unique=True,
    )
    nome = models.CharField(max_length=100)
    descricao = models.TextField(blank=True)
    ativo = models.BooleanField(default=True, db_index=True)
    ordem = models.PositiveSmallIntegerField(default=0)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Módulo da plataforma'
        verbose_name_plural = 'Módulos da plataforma'
        ordering = ('ordem', 'nome', 'codigo')

    def __str__(self):
        return self.nome

class ModuloEmpresa(models.Model):
    empresa = models.ForeignKey(
        Empresa,
        on_delete=models.CASCADE,
        related_name='modulos_configurados',
    )
    modulo = models.ForeignKey(
        Modulo,
        on_delete=models.PROTECT,
        related_name='empresas_configuradas',
    )
    nome_exibicao = models.CharField(
        max_length=100,
        blank=True,
        default='',
    )
    habilitado = models.BooleanField(default=False, db_index=True)
    configurado_por = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='modulos_empresa_configurados',
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Módulo por empresa'
        verbose_name_plural = 'Módulos por empresa'
        ordering = ('empresa__nome', 'modulo__ordem', 'modulo__nome')
        constraints = [
            models.UniqueConstraint(
                fields=('empresa', 'modulo'),
                name='empresa_modulo_unico',
            ),
        ]
        indexes = [
            models.Index(
                fields=('empresa', 'habilitado'),
                name='empresa_modulo_habil_idx',
            ),
        ]

    def __str__(self):
        estado = 'habilitado' if self.habilitado else 'desabilitado'
        return f'{self.empresa} | {self.modulo.codigo} | {estado}'

    @property
    def nome_apresentacao(self):
        return self.nome_exibicao.strip() or self.modulo.nome

class TermoEmpresa(models.Model):
    class Chave(models.TextChoices):
        EMPRESA = 'empresa', 'Empresa'
        EQUIPAMENTO = 'equipamento', 'Equipamento'
        BASE = 'base', 'Base'
        REGIONAL = 'regional', 'Regional'
        MANUTENCAO = 'manutencao', 'Manutenção'
        USUARIO = 'usuario', 'Usuário'
        DOCUMENTACAO = 'documentacao', 'Documentação'

    empresa = models.ForeignKey(
        Empresa,
        on_delete=models.CASCADE,
        related_name='termos_personalizados',
    )
    chave = models.CharField(
        max_length=100,
        choices=Chave.choices,
    )
    valor_singular = models.CharField(
        max_length=150,
        blank=True,
        default='',
    )
    valor_plural = models.CharField(
        max_length=150,
        blank=True,
        default='',
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Termo por empresa'
        verbose_name_plural = 'Termos por empresa'
        ordering = ('empresa__nome', 'chave')
        constraints = [
            models.UniqueConstraint(
                fields=('empresa', 'chave'),
                name='termo_empresa_unico',
            ),
            models.CheckConstraint(
                condition=Q(chave__in=(
                    'empresa',
                    'equipamento',
                    'base',
                    'regional',
                    'manutencao',
                    'usuario',
                    'documentacao',
                )),
                name='termo_empresa_chave_valida',
            ),
        ]

    def __str__(self):
        return f'{self.empresa} | {self.chave}'

class CategoriaEquipamentoEmpresa(models.Model):
    aliases = models.JSONField(default=list, blank=True)
    limite_checklist_por_pessoas = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='Margem adicional ao número de pessoas. Vazio desabilita o limite.',
    )
    referencia_capacidade = models.BooleanField(default=False)

    def save(self, *args, **kwargs):
        if not isinstance(self.aliases, list) or any(
            not isinstance(alias, str) or not alias.strip()
            for alias in self.aliases
        ):
            raise ValidationError({'aliases': 'Informe uma lista de nomes alternativos válidos.'})
        aliases_normalizados = []
        vistos = set()
        for alias in self.aliases:
            alias = alias.strip()
            chave = alias.casefold()
            if chave not in vistos:
                vistos.add(chave)
                aliases_normalizados.append(alias)
        self.aliases = aliases_normalizados
        if type(self).objects.filter(
            empresa_id=self.empresa_id, nome__iexact=self.nome,
        ).exclude(pk=self.pk).exists():
            raise ValidationError({'nome': 'Já existe esta categoria na empresa.'})
        if self.ativo and self.referencia_capacidade and type(self).objects.filter(
            empresa_id=self.empresa_id,
            ativo=True,
            referencia_capacidade=True,
        ).exclude(pk=self.pk).exists():
            raise ValidationError({
                'referencia_capacidade': 'A empresa já possui uma categoria de referência ativa.'
            })
        return super().save(*args, **kwargs)

    empresa = models.ForeignKey(
        Empresa,
        on_delete=models.CASCADE,
        related_name='categorias_equipamento',
    )
    nome = models.CharField(max_length=100)
    ativo = models.BooleanField(default=True, db_index=True)
    ordem = models.PositiveSmallIntegerField(default=0)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Categoria de equipamento por empresa'
        verbose_name_plural = 'Categorias de equipamento por empresa'
        ordering = ('empresa__nome', 'ordem', 'nome')
        constraints = [
            models.UniqueConstraint(
                fields=('empresa', 'nome'),
                name='categoria_equipamento_empresa_unica',
            ),
        ]
        indexes = [
            models.Index(
                fields=('empresa', 'ativo', 'ordem'),
                name='categoria_emp_ativa_ord_idx',
            ),
        ]

    def __str__(self):
        return f'{self.empresa} | {self.nome}'

class SecaoDocumentacaoEmpresa(models.Model):
    class Codigo(models.TextChoices):
        BIBLIOTECA = 'biblioteca', 'Biblioteca'
        MANUAIS = 'manuais', 'Manuais de equipamentos'
        DRIVERS = 'drivers', 'Drivers'
        RESOLUCOES = 'resolucoes', 'Resolução de problemas'
        CHECKLISTS = 'checklists', 'Checklist de clientes'
        VIDEOS = 'videos', 'Vídeos'

    empresa = models.ForeignKey(
        Empresa,
        on_delete=models.CASCADE,
        related_name='secoes_documentacao',
    )
    codigo = models.CharField(
        max_length=30,
        choices=Codigo.choices,
    )
    habilitado = models.BooleanField(default=False, db_index=True)
    permite_conteudo_global_legado = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            'Libera, de forma explícita, o acervo histórico sem empresa proprietária.'
        ),
    )
    nome_exibicao = models.CharField(
        max_length=100,
        blank=True,
        default='',
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Seção de documentação por empresa'
        verbose_name_plural = 'Seções de documentação por empresa'
        ordering = ('empresa__nome', 'codigo')
        constraints = [
            models.UniqueConstraint(
                fields=('empresa', 'codigo'),
                name='secao_documentacao_empresa_unica',
            ),
            models.CheckConstraint(
                condition=Q(codigo__in=(
                    'biblioteca',
                    'manuais',
                    'drivers',
                    'resolucoes',
                    'checklists',
                    'videos',
                )),
                name='secao_documentacao_codigo_valido',
            ),
        ]

    @property
    def nome_apresentacao(self):
        return self.nome_exibicao.strip() or self.get_codigo_display()

    def __str__(self):
        return f'{self.empresa} | {self.codigo}'

class RelacionamentoEmpresa(models.Model):
    empresa_origem = models.ForeignKey(
        Empresa,
        on_delete=models.CASCADE,
        related_name='relacionamentos_saida',
    )
    empresa_destino = models.ForeignKey(
        Empresa,
        on_delete=models.CASCADE,
        related_name='relacionamentos_entrada',
    )
    ativo = models.BooleanField(default=True, db_index=True)
    compartilha_suporte_chamados = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            'Permite que usuários do grupo de suporte atendam chamados da '
            'origem e do destino, sem ampliar outros módulos.'
        ),
    )
    criado_por = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='relacionamentos_empresa_criados',
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Relacionamento entre empresas'
        verbose_name_plural = 'Relacionamentos entre empresas'
        ordering = ('empresa_origem__nome', 'empresa_destino__nome')
        constraints = [
            models.UniqueConstraint(
                fields=('empresa_origem', 'empresa_destino'),
                name='empresa_relacao_direcional_unica',
            ),
            models.CheckConstraint(
                condition=~Q(empresa_origem=models.F('empresa_destino')),
                name='empresa_relacao_destinos_distintos',
            ),
        ]

    def clean(self):
        super().clean()
        if (
            self.empresa_origem_id
            and self.empresa_origem_id == self.empresa_destino_id
        ):
            raise ValidationError(
                {'empresa_destino': 'A empresa de destino deve ser diferente da origem.'}
            )

    def __str__(self):
        return f'{self.empresa_origem} -> {self.empresa_destino}'

class CapacidadeRelacionamentoEmpresa(models.Model):
    class Recurso(models.TextChoices):
        OPERACAO = 'OPERACAO', 'Operação do tenant'
        EQUIPAMENTOS = 'EQUIPAMENTOS', 'Equipamentos'
        ESTOQUE = 'ESTOQUE', 'Estoque'
        SICK = 'SICK', 'SICK'
        TRANSFERENCIAS = 'TRANSFERENCIAS', 'Transferências'
        EMPRESTIMOS = 'EMPRESTIMOS', 'Empréstimos'
        INSUMOS = 'INSUMOS', 'Insumos'
        CHECKLISTS = 'CHECKLISTS', 'Checklists'
        INVENTARIOS = 'INVENTARIOS', 'Inventários'
        CHAMADOS = 'CHAMADOS', 'Chamados'
        COMPRAS = 'COMPRAS', 'Compras'
        CATALOGO = 'CATALOGO', 'Catálogo'
        ORDENS_SERVICO = 'ORDENS_SERVICO', 'Ordens de serviço'
        AUDITORIAS = 'AUDITORIAS', 'Auditorias'
        DOCUMENTACAO = 'DOCUMENTACAO', 'Documentação'
        INTEGRACOES = 'INTEGRACOES', 'Integrações'
        TORY = 'TORY', 'Tory'
        USUARIOS = 'USUARIOS', 'Usuários'

    class Acao(models.TextChoices):
        VISUALIZAR = 'VISUALIZAR', 'Visualizar'
        CRIAR = 'CRIAR', 'Criar'
        EDITAR = 'EDITAR', 'Editar'
        MOVIMENTAR = 'MOVIMENTAR', 'Movimentar'
        ATENDER = 'ATENDER', 'Atender'
        APROVAR = 'APROVAR', 'Aprovar'
        EXPORTAR = 'EXPORTAR', 'Exportar'
        ADMINISTRAR = 'ADMINISTRAR', 'Administrar'

    relacionamento = models.ForeignKey(
        RelacionamentoEmpresa,
        on_delete=models.CASCADE,
        related_name='capacidades',
    )
    recurso = models.CharField(max_length=30, choices=Recurso.choices)
    acao = models.CharField(max_length=20, choices=Acao.choices)
    ativo = models.BooleanField(default=True, db_index=True)
    criado_por = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='capacidades_empresa_criadas',
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Capability de relacionamento entre empresas'
        verbose_name_plural = 'Capabilities de relacionamentos entre empresas'
        ordering = ('relacionamento', 'recurso', 'acao')
        constraints = [
            models.UniqueConstraint(
                fields=('relacionamento', 'recurso', 'acao'),
                name='empresa_relacao_capacidade_unica',
            ),
        ]
        indexes = [
            models.Index(
                fields=('ativo', 'recurso', 'acao'),
                name='empresa_cap_ativa_idx',
            ),
        ]

    def __str__(self):
        return f'{self.relacionamento} | {self.recurso}:{self.acao}'

class Base(models.Model):
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, related_name="bases")
    nome = models.CharField(max_length=100)
    grupo_regional = models.ForeignKey('GrupoRegional', null=True, blank=True, on_delete=models.SET_NULL, related_name='bases')

    def __str__(self):
        return f"{self.nome} ({self.empresa.nome})"


class Colaborador(models.Model):
    empresa = models.ForeignKey(
        Empresa,
        on_delete=models.CASCADE,
        related_name='colaboradores',
    )
    base = models.ForeignKey(
        Base,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='colaboradores',
    )
    usuario = models.OneToOneField(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='colaborador_custodia',
    )
    nome = models.CharField(max_length=200)
    email = models.EmailField(blank=True)
    telefone = models.CharField(max_length=20, blank=True)
    matricula = models.CharField('Matrícula', max_length=50, blank=True)
    cargo_funcao = models.CharField('Cargo/função', max_length=120, blank=True)
    setor = models.CharField(max_length=120, blank=True)
    ativo = models.BooleanField(default=True, db_index=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Colaborador'
        verbose_name_plural = 'Colaboradores'
        ordering = ('nome', 'id')
        constraints = [
            models.UniqueConstraint(
                fields=('empresa', 'matricula'),
                condition=~Q(matricula=''),
                name='colaborador_empresa_matricula_unica',
            ),
        ]
        indexes = [
            models.Index(
                fields=('empresa', 'ativo', 'base'),
                name='colaborador_escopo_ativo_idx',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.base_id and self.empresa_id and self.base.empresa_id != self.empresa_id:
            errors['base'] = 'A Base deve pertencer à mesma empresa do colaborador.'
        if self.usuario_id:
            if not self.usuario.is_active:
                errors['usuario'] = 'O usuário vinculado deve estar ativo.'
            elif not self.usuario.is_superuser:
                empresa_usuario_id = Perfil.objects.filter(
                    user_id=self.usuario_id,
                ).values_list('empresa_id', flat=True).first()
                if empresa_usuario_id != self.empresa_id:
                    errors['usuario'] = (
                        'O usuário deve pertencer à mesma empresa do colaborador.'
                    )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.nome = (self.nome or '').strip()
        self.email = (self.email or '').strip().lower()
        self.telefone = (self.telefone or '').strip()
        self.matricula = (self.matricula or '').strip()
        self.cargo_funcao = (self.cargo_funcao or '').strip()
        self.setor = (self.setor or '').strip()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.nome


class LocalFisico(models.Model):
    class Tipo(models.TextChoices):
        ESCRITORIO = 'ESCRITORIO', 'Escritório'
        BASE_LOGISTICA = 'BASE_LOGISTICA', 'Base Logística'
        DEPOSITO = 'DEPOSITO', 'Depósito'
        OUTRO = 'OUTRO', 'Outro'

    empresa = models.ForeignKey(
        Empresa,
        on_delete=models.CASCADE,
        related_name='locais_fisicos',
    )
    bases = models.ManyToManyField(
        Base,
        through='VinculoBaseLocalFisico',
        related_name='locais_fisicos',
    )
    nome = models.CharField(max_length=150)
    tipo = models.CharField(max_length=20, choices=Tipo.choices)
    logradouro = models.CharField(max_length=180)
    numero = models.CharField(max_length=30)
    complemento = models.CharField(max_length=100, blank=True)
    bairro = models.CharField(max_length=100)
    cidade = models.CharField(max_length=100)
    uf = models.CharField(max_length=2)
    cep = models.CharField(max_length=9)
    ativo = models.BooleanField(default=True, db_index=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Local físico'
        verbose_name_plural = 'Locais físicos'
        ordering = ('nome', 'id')
        constraints = [
            models.UniqueConstraint(
                fields=('empresa', 'nome'),
                name='local_fisico_empresa_nome_unico',
            ),
            models.CheckConstraint(
                condition=Q(
                    tipo__in=('ESCRITORIO', 'BASE_LOGISTICA', 'DEPOSITO', 'OUTRO'),
                ),
                name='local_fisico_tipo_valido',
            ),
        ]
        indexes = [
            models.Index(
                fields=('empresa', 'ativo', 'tipo'),
                name='local_fisico_escopo_idx',
            ),
        ]

    def save(self, *args, **kwargs):
        self.nome = (self.nome or '').strip()
        self.logradouro = (self.logradouro or '').strip()
        self.numero = (self.numero or '').strip()
        self.complemento = (self.complemento or '').strip()
        self.bairro = (self.bairro or '').strip()
        self.cidade = (self.cidade or '').strip()
        self.uf = (self.uf or '').strip().upper()
        self.cep = (self.cep or '').strip()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.nome} - {self.cidade}/{self.uf}'


class VinculoBaseLocalFisico(models.Model):
    local_fisico = models.ForeignKey(
        LocalFisico,
        on_delete=models.CASCADE,
        related_name='vinculos_base',
    )
    base = models.OneToOneField(
        Base,
        on_delete=models.CASCADE,
        related_name='vinculo_local_fisico',
    )
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Vínculo de Base com local físico'
        verbose_name_plural = 'Vínculos de Bases com locais físicos'
        ordering = ('local_fisico', 'base')
        constraints = [
            models.UniqueConstraint(
                fields=('local_fisico', 'base'),
                name='local_fisico_base_unica',
            ),
        ]

    def clean(self):
        super().clean()
        if not self.local_fisico_id or not self.base_id:
            return
        empresa_origem_id = self.local_fisico.empresa_id
        empresa_destino_id = self.base.empresa_id
        if empresa_origem_id == empresa_destino_id:
            return
        autorizado = RelacionamentoEmpresa.objects.filter(
            empresa_origem_id=empresa_origem_id,
            empresa_destino_id=empresa_destino_id,
            ativo=True,
            capacidades__recurso=CapacidadeRelacionamentoEmpresa.Recurso.OPERACAO,
            capacidades__acao=CapacidadeRelacionamentoEmpresa.Acao.ADMINISTRAR,
            capacidades__ativo=True,
        ).exists()
        if not autorizado:
            raise ValidationError({
                'base': (
                    'O compartilhamento com uma Base de outra empresa exige '
                    'relacionamento operacional explícito.'
                ),
            })

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.base} → {self.local_fisico}'


class Custodia(models.Model):
    class TipoAssinatura(models.TextChoices):
        PRESENCIAL = 'PRESENCIAL', 'Assinatura presencial'
        ELETRONICA = 'ELETRONICA', 'Assinatura eletrônica'

    class ModalidadeCustodiante(models.TextChoices):
        COLABORADOR = 'COLABORADOR', 'Colaborador'
        PRESTADOR = 'PRESTADOR', 'Prestador de serviços'

    class Status(models.TextChoices):
        RASCUNHO = 'RASCUNHO', 'Rascunho'
        ATIVA = 'ATIVA', 'Ativa'
        EM_DEVOLUCAO = 'EM_DEVOLUCAO', 'Em devolução'
        FINALIZADA = 'FINALIZADA', 'Finalizada'
        CANCELADA = 'CANCELADA', 'Cancelada'

    class CondicaoGeral(models.TextChoices):
        NAO_INFORMADA = 'NAO_INFORMADA', 'Não informada'
        NOVO = 'NOVO', 'Novo'
        BOM = 'BOM', 'Bom'
        REGULAR = 'REGULAR', 'Regular'
        AVARIADO = 'AVARIADO', 'Avariado'

    STATUS_VIGENTES = (Status.ATIVA, Status.EM_DEVOLUCAO)

    empresa = models.ForeignKey(
        Empresa,
        on_delete=models.PROTECT,
        related_name='custodias',
    )
    local_fisico_livre = models.CharField(
        'Local físico informado', max_length=200, blank=True, default='',
    )
    colaborador = models.ForeignKey(
        Colaborador,
        on_delete=models.PROTECT,
        related_name='custodias',
    )
    base = models.ForeignKey(
        Base,
        on_delete=models.PROTECT,
        related_name='custodias',
    )
    local_fisico = models.ForeignKey(
        LocalFisico,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='custodias',
    )
    data_entrega = models.DateField(default=timezone.localdate, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.RASCUNHO,
        db_index=True,
    )
    condicao_geral = models.CharField(
        'Condição geral na entrega',
        max_length=20,
        choices=CondicaoGeral.choices,
        default=CondicaoGeral.NAO_INFORMADA,
    )
    observacao = models.TextField(blank=True)
    modalidade_custodiante = models.CharField(
        max_length=20,
        choices=ModalidadeCustodiante.choices,
        default=ModalidadeCustodiante.COLABORADOR,
    )
    tipo_assinatura = models.CharField(
        'Forma de assinatura',
        max_length=20,
        choices=TipoAssinatura.choices,
        default=TipoAssinatura.PRESENCIAL,
    )
    razao_social_responsavel = models.CharField(max_length=200, blank=True, default='')
    cnpj_responsavel = models.CharField(max_length=20, blank=True, default='')
    custodiante_cpf = models.CharField('CPF do custodiante', max_length=20, blank=True, default='')
    custodiante_identificacao = models.CharField(
        'Identificação do custodiante', max_length=100, blank=True, default='',
    )
    custodiante_funcao_atividade = models.CharField(
        'Função / atividade', max_length=150, blank=True, default='',
    )
    custodiante_email = models.EmailField('E-mail do custodiante', blank=True, default='')
    empresa_contratada = models.CharField(max_length=200, blank=True, default='')
    cnpj_contratada = models.CharField(max_length=20, blank=True, default='')
    responsavel_entrega_nome = models.CharField(max_length=200, blank=True, default='')
    responsavel_entrega_email = models.EmailField(
        'E-mail do responsável pela entrega', blank=True, default='',
    )
    testemunha_1_nome = models.CharField(max_length=200, blank=True, default='')
    testemunha_1_cpf = models.CharField(max_length=20, blank=True, default='')
    testemunha_1_email = models.EmailField(blank=True, default='')
    testemunha_2_nome = models.CharField(max_length=200, blank=True, default='')
    testemunha_2_cpf = models.CharField(max_length=20, blank=True, default='')
    testemunha_2_email = models.EmailField(blank=True, default='')
    registrado_por = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='custodias_registradas',
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Custódia'
        verbose_name_plural = 'Custódias'
        ordering = ('-data_entrega', '-id')
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    status__in=(
                        'RASCUNHO', 'ATIVA', 'EM_DEVOLUCAO', 'FINALIZADA',
                        'CANCELADA',
                    ),
                ),
                name='custodia_status_valido',
            ),
            models.CheckConstraint(
                condition=Q(
                    condicao_geral__in=(
                        'NAO_INFORMADA', 'NOVO', 'BOM', 'REGULAR', 'AVARIADO',
                    ),
                ),
                name='custodia_condicao_geral_valida',
            ),
            models.CheckConstraint(
                condition=Q(tipo_assinatura__in=('PRESENCIAL', 'ELETRONICA')),
                name='custodia_tipo_assinatura_valido',
            ),
        ]
        indexes = [
            models.Index(
                fields=('empresa', 'status', 'data_entrega'),
                name='custodia_empresa_status_idx',
            ),
            models.Index(
                fields=('colaborador', 'status'),
                name='custodia_colab_status_idx',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.colaborador_id and self.empresa_id:
            if self.colaborador.empresa_id != self.empresa_id:
                errors['colaborador'] = (
                    'O colaborador deve pertencer à mesma empresa da Custódia.'
                )
            elif not self.colaborador.ativo:
                errors['colaborador'] = 'O colaborador deve estar ativo.'
        if self.base_id and self.empresa_id and self.base.empresa_id != self.empresa_id:
            errors['base'] = 'A Base deve pertencer à mesma empresa da Custódia.'
        if self.local_fisico_id and self.base_id:
            vinculado = VinculoBaseLocalFisico.objects.filter(
                local_fisico_id=self.local_fisico_id,
                base_id=self.base_id,
            ).exists()
            if not vinculado:
                errors['local_fisico'] = (
                    'O Local Físico deve estar explicitamente vinculado à Base.'
                )
        if self.registrado_por_id and not self.registrado_por.is_active:
            errors['registrado_por'] = 'O responsável pelo registro deve estar ativo.'
        if self.tipo_assinatura == self.TipoAssinatura.ELETRONICA:
            obrigatorios = {
                'custodiante_email': 'Informe o e-mail do custodiante para a assinatura eletrônica.',
                'responsavel_entrega_nome': 'Informe o responsável pela entrega.',
                'responsavel_entrega_email': 'Informe o e-mail do responsável pela entrega.',
                'testemunha_1_nome': 'Informe a primeira testemunha.',
                'testemunha_1_email': 'Informe o e-mail da primeira testemunha.',
                'testemunha_2_nome': 'Informe a segunda testemunha.',
                'testemunha_2_email': 'Informe o e-mail da segunda testemunha.',
            }
            for campo, mensagem in obrigatorios.items():
                if not (getattr(self, campo, '') or '').strip():
                    errors[campo] = mensagem
        if self.pk and self.status in self.STATUS_VIGENTES:
            itens = ItemCustodia.objects.filter(custodia_id=self.pk)
            equipamentos = itens.exclude(equipamento_id=None).values('equipamento_id')
            linhas = itens.exclude(linha_movel_id=None).values('linha_movel_id')
            conflitos = ItemCustodia.objects.filter(vigente=True).exclude(
                custodia_id=self.pk,
            ).filter(
                Q(equipamento_id__in=equipamentos)
                | Q(linha_movel_id__in=linhas)
            )
            if conflitos.exists():
                errors['status'] = (
                    'Um ou mais ativos já possuem outra Custódia vigente.'
                )
        if errors:
            raise ValidationError(errors)

    @property
    def vigente(self):
        return self.status in self.STATUS_VIGENTES

    @property
    def nome_empresa_documento(self):
        return (
            self.empresa_contratada
            or self.razao_social_responsavel
            or (self.empresa.nome if self.empresa_id else '')
        )

    @property
    def local_fisico_documento(self):
        return (
            self.local_fisico_livre
            or (self.local_fisico.nome if self.local_fisico_id else '')
            or (self.base.nome if self.base_id else '')
        )

    def save(self, *args, **kwargs):
        with transaction.atomic():
            responsavel_anterior = None
            status_anterior = None
            if self.pk:
                anterior = Custodia.objects.filter(pk=self.pk).values(
                    'colaborador__nome', 'status',
                ).first()
                if anterior:
                    responsavel_anterior = anterior['colaborador__nome']
                    status_anterior = anterior['status']
            for campo in (
                'observacao', 'local_fisico_livre',
                'razao_social_responsavel', 'cnpj_responsavel',
                'custodiante_cpf', 'custodiante_identificacao',
                'custodiante_funcao_atividade', 'custodiante_email',
                'empresa_contratada', 'cnpj_contratada',
                'responsavel_entrega_nome', 'responsavel_entrega_email',
                'testemunha_1_nome',
                'testemunha_1_cpf', 'testemunha_1_email', 'testemunha_2_nome',
                'testemunha_2_cpf', 'testemunha_2_email',
            ):
                valor = (getattr(self, campo, '') or '').strip()
                if campo.endswith('_email'):
                    valor = valor.lower()
                setattr(self, campo, valor)
            self.full_clean()
            super().save(*args, **kwargs)
            itens = ItemCustodia.objects.filter(custodia_id=self.pk)
            itens.filter(devolvido_em__isnull=False).update(vigente=False)
            itens.filter(devolvido_em__isnull=True).update(vigente=self.vigente)
            from estoque.services.custodia_finalidade_service import (
                CustodiaFinalidadeService,
            )

            CustodiaFinalidadeService.sincronizar(self)
            from estoque.services.custodia_responsavel_legado_service import (
                CustodiaResponsavelLegadoService,
            )

            CustodiaResponsavelLegadoService.sincronizar_custodia(
                self,
                responsaveis_liberaveis=(
                    responsavel_anterior,
                    self.colaborador.nome if self.colaborador_id else None,
                ),
            )
            if (
                self.status == self.Status.ATIVA
                and status_anterior != self.Status.ATIVA
            ):
                from estoque.services.custodia_notificacao_service import (
                    CustodiaNotificacaoService,
                )

                CustodiaNotificacaoService.publicar(
                    evento=EventoNotificacaoCustodia.Evento.CUSTODIA_CRIADA,
                    custodia=self,
                    criado_por=self.registrado_por,
                )

    def __str__(self):
        return f'Custódia #{self.pk or "nova"} — {self.colaborador}'


class ItemCustodia(models.Model):
    custodia = models.ForeignKey(
        Custodia,
        on_delete=models.CASCADE,
        related_name='itens',
    )
    equipamento = models.ForeignKey(
        'Equipamento',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='itens_custodia',
    )
    linha_movel = models.ForeignKey(
        'LinhaMovel',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='itens_custodia',
    )
    condicao_entrega = models.CharField(
        'Condição na entrega',
        max_length=20,
        choices=Custodia.CondicaoGeral.choices,
        default=Custodia.CondicaoGeral.NAO_INFORMADA,
    )
    observacao = models.TextField(blank=True)
    acessorios_entregues = models.TextField(
        'Acessórios / dados complementares na entrega', blank=True, default='',
    )
    descricao_snapshot = models.CharField(max_length=255, editable=False)
    categoria_snapshot = models.CharField(max_length=100, blank=True, editable=False)
    modelo_snapshot = models.CharField(max_length=120, blank=True, editable=False)
    patrimonio_snapshot = models.CharField(max_length=100, blank=True, editable=False)
    numero_serie_snapshot = models.CharField(max_length=100, blank=True, editable=False)
    imei_snapshot = models.CharField(max_length=30, blank=True, editable=False)
    telefone_snapshot = models.CharField(max_length=20, blank=True, editable=False)
    iccid_snapshot = models.CharField(max_length=22, blank=True, editable=False)
    operadora_snapshot = models.CharField(max_length=100, blank=True, editable=False)
    vigente = models.BooleanField(default=False, editable=False, db_index=True)
    devolvido_em = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        db_index=True,
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Item de Custódia'
        verbose_name_plural = 'Itens de Custódia'
        ordering = ('id',)
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(equipamento__isnull=False, linha_movel__isnull=True)
                    | Q(equipamento__isnull=True, linha_movel__isnull=False)
                ),
                name='item_custodia_um_ativo',
            ),
            models.UniqueConstraint(
                fields=('custodia', 'equipamento'),
                condition=Q(equipamento__isnull=False),
                name='item_custodia_equipamento_unico',
            ),
            models.UniqueConstraint(
                fields=('custodia', 'linha_movel'),
                condition=Q(linha_movel__isnull=False),
                name='item_custodia_linha_unica',
            ),
            models.UniqueConstraint(
                fields=('equipamento',),
                condition=Q(vigente=True, equipamento__isnull=False),
                name='custodia_equipamento_vigente_unico',
            ),
            models.UniqueConstraint(
                fields=('linha_movel',),
                condition=Q(vigente=True, linha_movel__isnull=False),
                name='custodia_linha_vigente_unica',
            ),
            models.CheckConstraint(
                condition=Q(devolvido_em__isnull=True) | Q(vigente=False),
                name='item_cust_dev_nao_vigente',
            ),
        ]
        indexes = [
            models.Index(
                fields=('custodia', 'equipamento'),
                name='item_custodia_equip_idx',
            ),
            models.Index(
                fields=('custodia', 'linha_movel'),
                name='item_custodia_linha_idx',
            ),
        ]

    def _preencher_snapshot(self):
        if self.equipamento_id:
            equipamento = self.equipamento
            self.descricao_snapshot = (
                equipamento.produto.descricao
                if equipamento.produto_id
                else equipamento.codigo
            )
            self.modelo_snapshot = (
                equipamento.produto.modelo if equipamento.produto_id else ''
            )
            self.categoria_snapshot = (
                equipamento.produto.categoria if equipamento.produto_id else ''
            )
            self.patrimonio_snapshot = equipamento.patrimonio or ''
            self.numero_serie_snapshot = equipamento.numero_serie or ''
            self.imei_snapshot = str(getattr(equipamento, 'imei', '') or '')
            self.telefone_snapshot = ''
            self.iccid_snapshot = ''
            self.operadora_snapshot = ''
        elif self.linha_movel_id:
            linha = self.linha_movel
            self.descricao_snapshot = 'Linha móvel'
            self.categoria_snapshot = 'Chip / linha móvel'
            self.modelo_snapshot = ''
            self.patrimonio_snapshot = ''
            self.numero_serie_snapshot = ''
            self.imei_snapshot = ''
            self.telefone_snapshot = linha.numero_normalizado or ''
            self.iccid_snapshot = linha.iccid or ''
            self.operadora_snapshot = linha.operadora.nome if linha.operadora_id else ''

    def clean(self):
        super().clean()
        errors = {}
        if bool(self.equipamento_id) == bool(self.linha_movel_id):
            errors['equipamento'] = (
                'Informe exatamente um Equipamento ou uma Linha Móvel.'
            )
        if self.pk:
            original = ItemCustodia.objects.filter(pk=self.pk).values(
                'equipamento_id', 'linha_movel_id', 'custodia_id',
                'devolvido_em',
            ).first()
            if original and (
                original['equipamento_id'] != self.equipamento_id
                or original['linha_movel_id'] != self.linha_movel_id
                or original['custodia_id'] != self.custodia_id
            ):
                errors['equipamento'] = (
                    'O ativo e a Custódia do item histórico não podem ser alterados.'
                )
            if original and original['devolvido_em'] != self.devolvido_em:
                errors['devolvido_em'] = (
                    'A devolução do item deve ser registrada pelo fluxo de Custódia.'
                )
        if self.custodia_id and self.equipamento_id:
            if self.equipamento.regional.empresa_id != self.custodia.empresa_id:
                errors['equipamento'] = (
                    'O Equipamento deve pertencer à empresa da Custódia.'
                )
            elif self.equipamento.regional_id != self.custodia.base_id:
                errors['equipamento'] = (
                    'O Equipamento deve pertencer à Base da Custódia.'
                )
        if self.custodia_id and self.linha_movel_id:
            if self.linha_movel.empresa_id != self.custodia.empresa_id:
                errors['linha_movel'] = (
                    'A Linha Móvel deve pertencer à empresa da Custódia.'
                )
            elif self.linha_movel.base_id != self.custodia.base_id:
                errors['linha_movel'] = (
                    'A Linha Móvel deve pertencer à Base da Custódia.'
                )
        if self.custodia_id and (self.equipamento_id or self.linha_movel_id):
            from estoque.services.custodia_elegibilidade_service import (
                CustodiaElegibilidadeService,
            )

            ativo = self.equipamento if self.equipamento_id else self.linha_movel
            if not CustodiaElegibilidadeService.permite(
                empresa=self.custodia.empresa,
                ativo=ativo,
            ):
                campo = 'equipamento' if self.equipamento_id else 'linha_movel'
                errors[campo] = 'O ativo não é elegível para Custódia pessoal.'
        if self.custodia_id:
            self.vigente = self.custodia.vigente and self.devolvido_em is None
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self._state.adding:
            self._preencher_snapshot()
        if self.custodia_id:
            self.vigente = self.custodia.vigente and self.devolvido_em is None
        self.observacao = (self.observacao or '').strip()
        self.acessorios_entregues = (self.acessorios_entregues or '').strip()
        self.full_clean()
        super().save(*args, **kwargs)
        from estoque.services.custodia_finalidade_service import (
            CustodiaFinalidadeService,
        )

        CustodiaFinalidadeService.sincronizar(self.custodia)
        from estoque.services.custodia_responsavel_legado_service import (
            CustodiaResponsavelLegadoService,
        )

        CustodiaResponsavelLegadoService.sincronizar_custodia(self.custodia)

    @property
    def ativo_referenciado(self):
        return self.equipamento if self.equipamento_id else self.linha_movel

    def __str__(self):
        return f'{self.custodia} — {self.descricao_snapshot}'


class DevolucaoCustodia(models.Model):
    class ResultadoConferencia(models.TextChoices):
        COMPLETA = 'COMPLETA', 'Completa e sem divergências'
        RESSALVAS = 'RESSALVAS', 'Completa com ressalvas'
        PARCIAL = 'PARCIAL', 'Parcial'

    custodia = models.ForeignKey(
        Custodia,
        on_delete=models.PROTECT,
        related_name='devolucoes',
    )
    data_devolucao = models.DateTimeField(default=timezone.now, db_index=True)
    motivo = models.CharField(max_length=255)
    observacao = models.TextField(blank=True)
    resultado_conferencia = models.CharField(
        max_length=20,
        choices=ResultadoConferencia.choices,
        default=ResultadoConferencia.COMPLETA,
    )
    pendencias = models.TextField(blank=True, default='')
    responsavel_recebimento_email = models.EmailField(blank=True, default='')
    testemunha_1_nome = models.CharField(max_length=200, blank=True, default='')
    testemunha_1_cpf = models.CharField(max_length=20, blank=True, default='')
    testemunha_1_email = models.EmailField(blank=True, default='')
    testemunha_2_nome = models.CharField(max_length=200, blank=True, default='')
    testemunha_2_cpf = models.CharField(max_length=20, blank=True, default='')
    testemunha_2_email = models.EmailField(blank=True, default='')
    responsavel_recebimento = models.ForeignKey(
        Colaborador,
        on_delete=models.PROTECT,
        related_name='devolucoes_custodia_recebidas',
    )
    registrado_por = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='devolucoes_custodia_registradas',
    )
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Devolução de Custódia'
        verbose_name_plural = 'Devoluções de Custódia'
        ordering = ('-data_devolucao', '-id')
        indexes = [
            models.Index(
                fields=('custodia', 'data_devolucao'),
                name='devol_custodia_data_idx',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.custodia_id:
            if self.custodia.status not in Custodia.STATUS_VIGENTES:
                errors['custodia'] = (
                    'Somente uma Custódia vigente pode receber devoluções.'
                )
            if (
                self.data_devolucao
                and self.data_devolucao.date() < self.custodia.data_entrega
            ):
                errors['data_devolucao'] = (
                    'A devolução não pode ser anterior à entrega.'
                )
        if self.responsavel_recebimento_id and self.custodia_id:
            responsavel = self.responsavel_recebimento
            if responsavel.empresa_id != self.custodia.empresa_id:
                errors['responsavel_recebimento'] = (
                    'O responsável pelo recebimento deve pertencer à empresa '
                    'da Custódia.'
                )
            elif not responsavel.ativo:
                errors['responsavel_recebimento'] = (
                    'O responsável pelo recebimento deve estar ativo.'
                )
        if self.registrado_por_id and not self.registrado_por.is_active:
            errors['registrado_por'] = 'O responsável pelo registro deve estar ativo.'
        if self.pk:
            original = DevolucaoCustodia.objects.filter(pk=self.pk).values(
                'custodia_id', 'data_devolucao', 'responsavel_recebimento_id',
                'registrado_por_id',
            ).first()
            atual = {
                'custodia_id': self.custodia_id,
                'data_devolucao': self.data_devolucao,
                'responsavel_recebimento_id': self.responsavel_recebimento_id,
                'registrado_por_id': self.registrado_por_id,
            }
            if original and original != atual:
                errors['custodia'] = (
                    'Os dados estruturais da devolução histórica não podem ser alterados.'
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        for campo in (
            'motivo', 'observacao', 'pendencias',
            'responsavel_recebimento_email', 'testemunha_1_nome',
            'testemunha_1_cpf', 'testemunha_1_email', 'testemunha_2_nome',
            'testemunha_2_cpf', 'testemunha_2_email',
        ):
            valor = (getattr(self, campo, '') or '').strip()
            if campo.endswith('_email'):
                valor = valor.lower()
            setattr(self, campo, valor)
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'Devolução #{self.pk or "nova"} — {self.custodia}'


class ItemDevolucaoCustodia(models.Model):
    class Situacao(models.TextChoices):
        DEVOLVIDO = 'DEVOLVIDO', 'Devolvido'
        FALTANTE = 'FALTANTE', 'Faltante'

    devolucao = models.ForeignKey(
        DevolucaoCustodia,
        on_delete=models.CASCADE,
        related_name='itens',
    )
    item_custodia = models.ForeignKey(
        ItemCustodia,
        on_delete=models.PROTECT,
        related_name='registros_devolucao',
    )
    situacao = models.CharField(max_length=20, choices=Situacao.choices)
    condicao_devolucao = models.CharField(
        'Condição na devolução',
        max_length=20,
        choices=Custodia.CondicaoGeral.choices,
        default=Custodia.CondicaoGeral.NAO_INFORMADA,
    )
    observacao = models.TextField(blank=True)
    acessorios_devolvidos = models.TextField(blank=True, default='')
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Item de devolução de Custódia'
        verbose_name_plural = 'Itens de devolução de Custódia'
        ordering = ('id',)
        constraints = [
            models.UniqueConstraint(
                fields=('devolucao', 'item_custodia'),
                name='item_devolucao_custodia_unico',
            ),
            models.UniqueConstraint(
                fields=('item_custodia',),
                condition=Q(situacao='DEVOLVIDO'),
                name='item_custodia_devolvido_unico',
            ),
            models.CheckConstraint(
                condition=(
                    Q(situacao='DEVOLVIDO')
                    | Q(
                        situacao='FALTANTE',
                        condicao_devolucao='NAO_INFORMADA',
                    )
                ),
                name='item_dev_faltante_sem_condicao',
            ),
        ]
        indexes = [
            models.Index(
                fields=('devolucao', 'situacao'),
                name='item_devol_situacao_idx',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.devolucao_id and self.item_custodia_id:
            if self.item_custodia.custodia_id != self.devolucao.custodia_id:
                errors['item_custodia'] = (
                    'O item deve pertencer à Custódia desta devolução.'
                )
            elif self._state.adding and not self.item_custodia.vigente:
                errors['item_custodia'] = (
                    'Somente um item de Custódia vigente pode ser registrado.'
                )
        if (
            self.situacao == self.Situacao.DEVOLVIDO
            and self.condicao_devolucao == Custodia.CondicaoGeral.NAO_INFORMADA
        ):
            errors['condicao_devolucao'] = (
                'Informe a condição do item devolvido.'
            )
        if (
            self.situacao == self.Situacao.FALTANTE
            and self.condicao_devolucao != Custodia.CondicaoGeral.NAO_INFORMADA
        ):
            errors['condicao_devolucao'] = (
                'Item faltante não pode possuir condição de devolução.'
            )
        if self.pk:
            original = ItemDevolucaoCustodia.objects.filter(pk=self.pk).values(
                'devolucao_id', 'item_custodia_id', 'situacao',
                'condicao_devolucao',
            ).first()
            atual = {
                'devolucao_id': self.devolucao_id,
                'item_custodia_id': self.item_custodia_id,
                'situacao': self.situacao,
                'condicao_devolucao': self.condicao_devolucao,
            }
            if original and original != atual:
                errors['item_custodia'] = (
                    'A classificação histórica do item não pode ser alterada.'
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.observacao = (self.observacao or '').strip()
        self.acessorios_devolvidos = (self.acessorios_devolvidos or '').strip()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.devolucao} — {self.item_custodia}: {self.get_situacao_display()}'


class TermoEntregaCustodia(models.Model):
    custodia = models.OneToOneField(
        Custodia,
        on_delete=models.PROTECT,
        related_name='termo_entrega',
    )
    versao = models.PositiveSmallIntegerField(default=1, editable=False)
    dados_snapshot = models.JSONField(editable=False)
    arquivo_pdf = models.FileField(
        storage=termo_entrega_custodia_storage,
        upload_to=termo_entrega_custodia_upload_to,
        editable=False,
    )
    sha256 = models.CharField(max_length=64, editable=False)
    gerado_por = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='termos_entrega_custodia_gerados',
    )
    gerado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Termo de Entrega de Custódia'
        verbose_name_plural = 'Termos de Entrega de Custódia'
        ordering = ('-gerado_em', '-id')
        constraints = [
            models.CheckConstraint(
                condition=Q(versao__gte=1),
                name='termo_entrega_versao_positiva',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.custodia_id:
            permitidos = (
                Custodia.Status.ATIVA,
                Custodia.Status.EM_DEVOLUCAO,
                Custodia.Status.FINALIZADA,
            )
            if self.custodia.status not in permitidos:
                errors['custodia'] = (
                    'O Termo de Entrega exige uma Custódia ativada.'
                )
            elif not self.custodia.itens.exists():
                errors['custodia'] = (
                    'O Termo de Entrega exige ao menos um item de Custódia.'
                )
        if self.gerado_por_id and not self.gerado_por.is_active:
            errors['gerado_por'] = 'O usuário gerador deve estar ativo.'
        if not isinstance(self.dados_snapshot, dict) or not {
            'schema_version', 'custodia', 'empresa', 'base', 'colaborador', 'itens',
        }.issubset(self.dados_snapshot):
            errors['dados_snapshot'] = 'O snapshot do Termo de Entrega é inválido.'
        hash_normalizado = str(self.sha256 or '').strip().lower()
        if len(hash_normalizado) != 64 or any(
            caractere not in '0123456789abcdef' for caractere in hash_normalizado
        ):
            errors['sha256'] = 'O hash SHA-256 do documento é inválido.'
        else:
            self.sha256 = hash_normalizado
        if self.arquivo_pdf and not self.arquivo_pdf.name.lower().endswith('.pdf'):
            errors['arquivo_pdf'] = 'O Termo de Entrega deve ser um arquivo PDF.'
        if self.pk:
            errors['custodia'] = (
                'O Termo de Entrega é imutável após sua geração.'
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'Termo de Entrega #{self.pk or "novo"} — {self.custodia}'


class TermoDevolucaoCustodia(models.Model):
    devolucao = models.OneToOneField(
        DevolucaoCustodia,
        on_delete=models.PROTECT,
        related_name='termo_devolucao',
    )
    versao = models.PositiveSmallIntegerField(default=1, editable=False)
    dados_snapshot = models.JSONField(editable=False)
    arquivo_pdf = models.FileField(
        storage=termo_devolucao_custodia_storage,
        upload_to=termo_devolucao_custodia_upload_to,
        editable=False,
    )
    sha256 = models.CharField(max_length=64, editable=False)
    gerado_por = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='termos_devolucao_custodia_gerados',
    )
    gerado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Termo de Devolução de Custódia'
        verbose_name_plural = 'Termos de Devolução de Custódia'
        ordering = ('-gerado_em', '-id')
        constraints = [
            models.CheckConstraint(
                condition=Q(versao__gte=1),
                name='termo_devolucao_versao_positiva',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.devolucao_id and not self.devolucao.itens.exists():
            errors['devolucao'] = (
                'O Termo de Devolução exige ao menos um item classificado.'
            )
        if self.gerado_por_id and not self.gerado_por.is_active:
            errors['gerado_por'] = 'O usuário gerador deve estar ativo.'
        if not isinstance(self.dados_snapshot, dict) or not {
            'schema_version', 'devolucao', 'custodia', 'empresa', 'base',
            'colaborador', 'responsavel_recebimento', 'itens',
        }.issubset(self.dados_snapshot):
            errors['dados_snapshot'] = 'O snapshot do Termo de Devolução é inválido.'
        hash_normalizado = str(self.sha256 or '').strip().lower()
        if len(hash_normalizado) != 64 or any(
            caractere not in '0123456789abcdef' for caractere in hash_normalizado
        ):
            errors['sha256'] = 'O hash SHA-256 do documento é inválido.'
        else:
            self.sha256 = hash_normalizado
        if self.arquivo_pdf and not self.arquivo_pdf.name.lower().endswith('.pdf'):
            errors['arquivo_pdf'] = 'O Termo de Devolução deve ser um arquivo PDF.'
        if self.pk:
            errors['devolucao'] = (
                'O Termo de Devolução é imutável após sua geração.'
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'Termo de Devolução #{self.pk or "novo"} — {self.devolucao}'


class EventoNotificacaoCustodia(models.Model):
    class Evento(models.TextChoices):
        CUSTODIA_CRIADA = 'CUSTODIA_CRIADA', 'Custódia criada'
        TERMO_GERADO = 'TERMO_GERADO', 'Termo gerado'
        TERMO_ENVIADO = 'TERMO_ENVIADO', 'Termo enviado'
        TERMO_ASSINADO = 'TERMO_ASSINADO', 'Termo assinado'
        TERMO_CONCLUIDO = 'TERMO_CONCLUIDO', 'Termo concluído'
        DEVOLUCAO_REGISTRADA = 'DEVOLUCAO_REGISTRADA', 'Devolução registrada'

    empresa = models.ForeignKey(
        Empresa,
        on_delete=models.PROTECT,
        related_name='eventos_notificacao_custodia',
    )
    custodia = models.ForeignKey(
        Custodia,
        on_delete=models.PROTECT,
        related_name='eventos_notificacao',
    )
    devolucao = models.ForeignKey(
        DevolucaoCustodia,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='eventos_notificacao',
    )
    termo_entrega = models.ForeignKey(
        TermoEntregaCustodia,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='eventos_notificacao',
    )
    termo_devolucao = models.ForeignKey(
        TermoDevolucaoCustodia,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='eventos_notificacao',
    )
    envelope_docusign = models.ForeignKey(
        'integracao.DocusignEnvelope',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='eventos_notificacao_custodia',
    )
    comunicado = models.OneToOneField(
        'Comunicado',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='evento_custodia',
    )
    evento = models.CharField(max_length=30, choices=Evento.choices, db_index=True)
    event_key = models.CharField(max_length=160, unique=True, editable=False)
    titulo = models.CharField(max_length=180)
    mensagem = models.TextField()
    link = models.CharField(max_length=500, blank=True, default='')
    dados = models.JSONField(default=dict, blank=True, editable=False)
    criado_por = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='eventos_notificacao_custodia_criados',
    )
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Evento de notificação de Custódia'
        verbose_name_plural = 'Eventos de notificação de Custódia'
        ordering = ('criado_em', 'id')
        indexes = [
            models.Index(
                fields=('empresa', 'evento', 'criado_em'),
                name='notif_cust_empresa_evento_idx',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.custodia_id and self.empresa_id != self.custodia.empresa_id:
            errors['empresa'] = 'A empresa deve ser a mesma da Custódia.'
        if self.devolucao_id and self.devolucao.custodia_id != self.custodia_id:
            errors['devolucao'] = 'A devolução deve pertencer à Custódia.'
        if self.termo_entrega_id and self.termo_entrega.custodia_id != self.custodia_id:
            errors['termo_entrega'] = 'O Termo de Entrega deve pertencer à Custódia.'
        if (
            self.termo_devolucao_id
            and self.termo_devolucao.devolucao.custodia_id != self.custodia_id
        ):
            errors['termo_devolucao'] = 'O Termo de Devolução deve pertencer à Custódia.'
        if (
            self.envelope_docusign_id
            and self.envelope_docusign.custodia_id != self.custodia_id
        ):
            errors['envelope_docusign'] = 'O envelope deve pertencer à Custódia.'
        if self.criado_por_id and not self.criado_por.is_active:
            errors['criado_por'] = 'O usuário responsável deve estar ativo.'
        if self.pk:
            errors['evento'] = 'O evento oficial de notificação é imutável.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.evento} — {self.custodia}'


class EntregaNotificacaoCustodia(models.Model):
    class Canal(models.TextChoices):
        SISTEMA = 'SISTEMA', 'Sistema'
        EMAIL = 'EMAIL', 'E-mail'
        WHATSAPP = 'WHATSAPP', 'WhatsApp'

    class Status(models.TextChoices):
        PENDENTE = 'PENDENTE', 'Pendente'
        PROCESSANDO = 'PROCESSANDO', 'Processando'
        ENVIADA = 'ENVIADA', 'Enviada'
        ENTREGUE = 'ENTREGUE', 'Entregue'
        FALHA = 'FALHA', 'Falha'
        IGNORADA = 'IGNORADA', 'Ignorada'
        CANCELADA = 'CANCELADA', 'Cancelada'

    notificacao = models.ForeignKey(
        EventoNotificacaoCustodia,
        on_delete=models.CASCADE,
        related_name='entregas',
    )
    usuario = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='entregas_notificacao_custodia',
    )
    colaborador = models.ForeignKey(
        Colaborador,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='entregas_notificacao_custodia',
    )
    canal = models.CharField(max_length=20, choices=Canal.choices)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDENTE,
        db_index=True,
    )
    destinatario_nome = models.CharField(max_length=200)
    destino = models.CharField(max_length=254)
    provedor = models.CharField(max_length=100, blank=True, default='')
    template_codigo = models.CharField(max_length=100, blank=True, default='')
    parametros = models.JSONField(default=dict, blank=True)
    provider_message_id = models.CharField(max_length=255, blank=True, default='')
    provider_resposta = models.JSONField(default=dict, blank=True)
    idempotency_key = models.CharField(max_length=64, unique=True, editable=False)
    tentativas = models.PositiveIntegerField(default=0)
    proxima_tentativa_em = models.DateTimeField(null=True, blank=True, db_index=True)
    ultimo_erro = models.TextField(blank=True, default='')
    criada_em = models.DateTimeField(auto_now_add=True)
    processada_em = models.DateTimeField(null=True, blank=True)
    enviada_em = models.DateTimeField(null=True, blank=True)
    entregue_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Entrega de notificação de Custódia'
        verbose_name_plural = 'Entregas de notificação de Custódia'
        ordering = ('criada_em', 'id')
        constraints = [
            models.UniqueConstraint(
                fields=('notificacao', 'canal', 'destino'),
                name='notif_cust_evento_canal_destino_unico',
            ),
        ]
        indexes = [
            models.Index(
                fields=('canal', 'status', 'proxima_tentativa_em'),
                name='notif_cust_outbox_idx',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if (
            self.colaborador_id
            and self.colaborador.empresa_id != self.notificacao.empresa_id
        ):
            errors['colaborador'] = 'O colaborador deve pertencer à mesma empresa.'
        if self.usuario_id and not self.usuario.is_active:
            errors['usuario'] = 'O usuário destinatário deve estar ativo.'
        if not (self.destino or '').strip():
            errors['destino'] = 'Informe o destino da entrega.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.destino = (self.destino or '').strip().lower()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.notificacao.evento} — {self.canal}: {self.status}'


class EnderecoPostalBase(models.Model):
    base = models.OneToOneField(
        Base,
        on_delete=models.CASCADE,
        related_name="endereco_postal",
    )
    nome_destinatario = models.CharField(max_length=150, blank=True)
    logradouro = models.CharField(max_length=180)
    numero = models.CharField(max_length=30)
    complemento = models.CharField(max_length=100, blank=True)
    bairro = models.CharField(max_length=100)
    cidade = models.CharField(max_length=100)
    uf = models.CharField(max_length=2)
    cep = models.CharField(max_length=9)
    telefone = models.CharField(max_length=20, blank=True)
    responsavel = models.CharField(max_length=150, blank=True)
    documento = models.CharField(max_length=30, blank=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.base.nome} - {self.cidade}/{self.uf}"

class Perfil(models.Model):

    class Idioma(models.TextChoices):
        PT_BR = "pt-br", "Português"
        ES = "es", "Español"
        EN = "en", "English"

    idioma = models.CharField(max_length=10, choices=Idioma.choices, default=Idioma.PT_BR)

    class Role(models.TextChoices):
        ADMIN = "admin", "Admin"
        GESTOR = "gestor", "Gestor"
        OPERADOR = "operador", "Operador"

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="perfil")
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, null=True, blank=True, related_name="perfis")
    regionais = models.ManyToManyField(Base, blank=True, related_name="perfis")
    bases_checklist = models.ManyToManyField(Base, blank=True, related_name="perfis_checklist")
    empresas_escopo_compras = models.ManyToManyField(
        Empresa,
        blank=True,
        related_name='perfis_compras',
    )
    empresas_acesso_adicional = models.ManyToManyField(
        Empresa,
        blank=True,
        related_name='perfis_com_acesso_adicional',
    )
    bases_escopo_compras = models.ManyToManyField(
        Base,
        blank=True,
        related_name='perfis_compras',
    )
    role = models.CharField(max_length=10, choices=Role.choices)
    telefone = models.CharField(max_length=20, blank=True, default="")
    telefone_alternativo = models.CharField(max_length=20, blank=True, default="")
    whatsapp_numero = models.CharField(max_length=20, blank=True, default="")
    whatsapp_ativo = models.BooleanField(default=False)
    whatsapp_consentimento_em = models.DateTimeField(null=True, blank=True)
    whatsapp_consentimento_origem = models.CharField(max_length=100, blank=True)
    whatsapp_revogado_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        permissions = [
            ('visualizar_usuarios', 'Pode visualizar usuários'),
            ('cadastrar_usuarios', 'Pode cadastrar usuários'),
            ('editar_usuarios', 'Pode editar usuários'),
            ('alterar_permissoes_usuario', 'Pode alterar permissões de usuários'),
            ('inativar_usuario', 'Pode inativar usuários'),
            ('reativar_usuario', 'Pode reativar usuários'),
            ('excluir_usuario', 'Pode excluir usuários'),
        ]

    def clean(self):
        super().clean()
        self._aplicar_idioma_obrigatorio()
        if not self.user_id:
            return
        user = self.user
        if user.is_active and not user.is_superuser and not self.empresa_id:
            raise ValidationError({
                'empresa': 'Usuários ativos que não são Superuser devem possuir uma empresa.',
            })

    @property
    def grupos_insumos(self):

        return self.user.groups.filter(
            name__startswith='INSUMOS_'
        )

    @property
    def is_solicitante_insumos(self):
        return self.user.groups.filter(
            name=GruposInsumos.SOLICITANTE
        ).exists()

    @property
    def is_compras_insumos(self):
        return self.user.groups.filter(
            name=GruposInsumos.COMPRAS
        ).exists()

    @property
    def is_planejamento_insumos(self):
        return self.user.groups.filter(
            name=GruposInsumos.PLANEJAMENTO
        ).exists()

    @property
    def is_financeiro_insumos(self):
        return self.user.groups.filter(
            name=GruposInsumos.FINANCEIRO
        ).exists()

    @property
    def is_executivo_insumos(self):
        return self.user.groups.filter(
            name=GruposInsumos.EXECUTIVO
        ).exists()

    @property
    def is_funcional_global(self):
        return (
            self.is_compras_insumos or
            self.is_planejamento_insumos or
            self.is_financeiro_insumos or
            self.is_executivo_insumos
        )

    @property
    def pode_ver_empresas_globais(self):
        return self.is_admin or self.is_funcional_global

    # -------- REGIONAIS --------
    @property
    def regionais_ids(self):
        return list(self.regionais.values_list('id', flat=True))

    @property
    def regionais_ativas(self):
        return self.regionais.all()

    @property
    def bases_checklist_ativas(self):
        if self.bases_checklist.exists():
            return self.bases_checklist.all()
        return self.regionais.all()

    @property
    def bases_checklist_ids(self):
        if self.bases_checklist.exists():
            return list(self.bases_checklist.values_list('id', flat=True))
        return self.regionais_ids

    # -------- ROLES --------
    @property
    def is_admin(self):
        return self.role == self.Role.ADMIN

    @property
    def is_gestor(self):
        return self.role == self.Role.GESTOR

    @property
    def is_operador(self):
        return self.role == self.Role.OPERADOR

    # -------- SAVE --------
    def _aplicar_idioma_obrigatorio(self):
        if not self.empresa_id:
            return False

        empresa = self._state.fields_cache.get('empresa')
        exige_espanhol = (
            empresa.exige_idioma_espanhol
            if empresa is not None
            else Empresa.objects.filter(
                pk=self.empresa_id,
                slug='inventory-latam',
            ).exists()
        )
        if exige_espanhol:
            self.idioma = self.Idioma.ES
        return exige_espanhol

    def save(self, *args, **kwargs):
        idioma_foi_imposto = self._aplicar_idioma_obrigatorio()
        update_fields = kwargs.get('update_fields')
        if update_fields is not None and idioma_foi_imposto:
            kwargs['update_fields'] = tuple(set(update_fields) | {'idioma'})
        super().save(*args, **kwargs)

        # Admin opera a empresa inteira e não usa Bases como limitador. O
        # vínculo principal com Empresa, porém, deve ser preservado.
        if self.is_admin:
            self.regionais.clear()
        else:
            self.empresas_acesso_adicional.clear()

    # -------- PERMISSÕES --------
    @property
    def pode_ver_tudo(self):
        return self.is_admin

    @property
    def pode_transferir(self):
        return self.is_admin or self.is_gestor

    @property
    def pode_receber(self):
        return self.is_admin or self.is_gestor

    @property
    def pode_aprovar(self):
        return self.is_admin

    @property
    def pode_marcar_sick(self):
        return self.is_admin or self.is_gestor or self.is_operador

class AuditoriaPermissaoUsuario(models.Model):
    usuario = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='auditorias_permissoes_recebidas',
    )
    permissao = models.CharField(max_length=150, db_index=True)
    valor_anterior = models.BooleanField()
    valor_novo = models.BooleanField()
    alterado_por = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='auditorias_permissoes_realizadas',
    )
    alterado_em = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-alterado_em', '-id']
        indexes = [
            models.Index(fields=['usuario', 'alterado_em']),
        ]

    def __str__(self):
        acao = 'CONCEDIDA' if self.valor_novo else 'REVOGADA'
        return f'{self.usuario} · {self.permissao} · {acao}'

class GrupoRegional(models.Model):

    nome = models.CharField(max_length=100, unique=True)
    gestor_principal = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='grupos_regionais')
    ativo = models.BooleanField(default=True)
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Grupo Regional'
        verbose_name_plural = 'Grupos Regionais'
        ordering = ['nome']

    def __str__(self):
        return self.nome

# ---------------- PRODUTO ----------------
class Produto(models.Model):

    class OrigemPreco(models.TextChoices):
        DOCUMENTO_COMPRA = 'DOCUMENTO_COMPRA', _('Documento de compra')
        INFORMADO_COMPRAS = 'INFORMADO_COMPRAS', _('Informado por Compras')
        ESTIMATIVA_MERCADO = 'ESTIMATIVA_MERCADO', _('Estimativa de mercado')
        LEGADO = 'LEGADO', _('Valor legado')
        SEM_PRECO_VALIDADO = 'SEM_PRECO_VALIDADO', _('Sem preço validado')

    codigo = models.CharField(max_length=50)
    descricao = models.CharField(max_length=255)
    fabricante = models.CharField(max_length=100)
    modelo = models.CharField(max_length=100)
    categoria = models.CharField(max_length=100, db_index=True)
    nome_resumido = models.CharField(max_length=120, blank=True)
    sku_fabricante = models.CharField(max_length=100, blank=True, db_index=True)
    subcategoria = models.CharField(max_length=100, blank=True)
    unidade_medida = models.CharField(max_length=20, default='UN')
    quantidade_embalagem = models.DecimalField(max_digits=12, decimal_places=4, default=1)
    especificacoes_tecnicas = models.JSONField(default=dict, blank=True)
    ativo = models.BooleanField(default=True, db_index=True)
    preco_referencia = models.DecimalField(
        max_digits=14, decimal_places=4, null=True, blank=True,
    )
    preco_origem = models.CharField(
        max_length=30,
        choices=OrigemPreco.choices,
        default=OrigemPreco.SEM_PRECO_VALIDADO,
        db_index=True,
    )
    preco_fonte = models.CharField(max_length=255, blank=True)
    preco_fornecedor = models.ForeignKey(
        'insumos.FornecedorInsumo',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='produtos_precificados',
    )
    preco_validado_por = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='produtos_precos_validados',
    )
    preco_validado_em = models.DateTimeField(null=True, blank=True)
    criado_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.PROTECT, related_name='produtos_criados'
    )
    empresa_catalogo_origem = models.ForeignKey(
        Empresa,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='produtos_catalogo_criados',
        help_text=_('Empresa que originou o item; vazio identifica um item técnico global.'),
    )
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        permissions = [
            ('visualizar_preco_produto', 'Pode visualizar preços de produtos'),
            ('definir_preco_produto', 'Pode definir preço inicial de produtos'),
            ('alterar_preco_produto', 'Pode alterar preços de produtos'),
            ('importar_preco_produto', 'Pode importar preços de produtos em lote'),
            ('visualizar_historico_preco_produto', 'Pode visualizar histórico de preços de produtos'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['empresa_catalogo_origem', 'codigo'],
                condition=Q(empresa_catalogo_origem__isnull=False),
                name='produto_codigo_empresa_origem_unico',
            ),
            models.UniqueConstraint(
                fields=['codigo'],
                condition=Q(empresa_catalogo_origem__isnull=True),
                name='produto_codigo_global_legado_unico',
            ),
        ]

    def __str__(self):
        return self.descricao

    def get_categoria_display(self):
        return str(self.categoria or '')

# ---------------- EQUIPAMENTO ----------------
class Equipamento(models.Model):
    class OrigemValor(models.TextChoices):
        DOCUMENTO_COMPRA = 'DOCUMENTO_COMPRA', _('Documento de compra')
        INFORMADO_COMPRAS = 'INFORMADO_COMPRAS', _('Informado por Compras')
        ESTIMATIVA_MERCADO = 'ESTIMATIVA_MERCADO', _('Estimativa de mercado')
        LEGADO_SEM_DOCUMENTO = 'LEGADO_SEM_DOCUMENTO', _('Legado sem documento')
        SEM_PRECO_VALIDADO = 'SEM_PRECO_VALIDADO', _('Sem preço validado')

    class CondicaoValor(models.TextChoices):
        NOVO = 'NOVO', _('Novo')
        USADO = 'USADO', _('Usado')
        RECONDICIONADO = 'RECONDICIONADO', _('Recondicionado')
    class Finalidade(models.TextChoices):
        OPERACIONAL = 'OPERACIONAL', _('Operacional')
        ADMINISTRATIVO = 'ADMINISTRATIVO', _('Administrativo')

    class Meta:
        indexes = [
            models.Index(fields=['status']),
            models.Index(fields=['regional']),
            models.Index(fields=['data_cadastro']),
        ]
        permissions = [
            ('visualizar_equipamentos', 'Pode visualizar equipamentos'),
            ('cadastrar_equipamentos', 'Pode cadastrar equipamentos'),
            ('editar_equipamentos', 'Pode editar equipamentos'),
            ('baixar_equipamentos', 'Pode baixar equipamentos'),
            ('transferir_equipamentos', 'Pode transferir equipamentos'),
            ('visualizar_historico_equipamentos', 'Pode visualizar histórico de equipamentos'),
            ('gerenciar_sick_equipamentos', 'Pode gerenciar SICK de equipamentos'),
        ]
    STATUS_CHOICES = [
        ('ATIVO', _('Ativo')),
        ('RESERVADO_TRANSFERENCIA', _('Reservado para Transferencia')),
        ('EM_TRANSITO', _('Em Transito')),
        ('MANUTENCAO', _('Manutencao')),
        ('SICK', _('Sick')),
        ('EM_USO', _('Em Uso')),
        ('EMPRESTADO', _('Emprestado')),
        ('BAIXA', _('Baixa')),
        ('INATIVO', _('Inativo')),
    ]

    produto = models.ForeignKey(Produto, null=True, on_delete=models.SET_NULL)
    # Identificadores variam conforme as capacidades configuradas no catálogo
    # da empresa. NULL mantém a unicidade dos valores informados e permite
    # vários ativos sem um identificador que não se aplique ao seu tipo.
    numero_serie = models.CharField(
        max_length=100,
        unique=True,
        null=True,
        blank=True,
    )
    patrimonio = models.CharField(
        max_length=100,
        unique=True,
        null=True,
        blank=True,
    )
    imei_1 = models.CharField(max_length=15, unique=True, null=True, blank=True)
    imei_2 = models.CharField(max_length=15, unique=True, null=True, blank=True)
    regional = models.ForeignKey(Base, on_delete=models.PROTECT)
    responsavel = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=40, choices=STATUS_CHOICES, default='ATIVO')
    finalidade = models.CharField(
        max_length=20,
        choices=Finalidade.choices,
        default=Finalidade.OPERACIONAL,
        db_index=True,
    )
    data_aquisicao = models.DateField(default=timezone.localdate)
    fornecedor = models.ForeignKey(
        'insumos.FornecedorInsumo', null=True, blank=True, on_delete=models.PROTECT,
        related_name='equipamentos_fornecidos',
    )
    custo_aquisicao = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    preco_referencia = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    origem_valor = models.CharField(
        max_length=30, choices=OrigemValor.choices, default=OrigemValor.SEM_PRECO_VALIDADO,
        db_index=True,
    )
    condicao_valor = models.CharField(
        max_length=20, choices=CondicaoValor.choices, default=CondicaoValor.NOVO,
    )
    documento_compra = models.CharField(max_length=120, blank=True)
    garantia_ate = models.DateField(null=True, blank=True)
    valor_validado_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.PROTECT,
        related_name='equipamentos_valor_validado',
    )
    valor_validado_em = models.DateTimeField(null=True, blank=True)
    foto = models.ImageField(upload_to='equipamentos/', null=True, blank=True)
    data_cadastro = models.DateTimeField(auto_now_add=True)
    data_atualizacao = models.DateTimeField(auto_now=True)
    codigo = models.CharField(max_length=50, unique=True)
    qr_code = models.ImageField(upload_to="qrcodes/", null=True, blank=True)
    observacao_operacional = models.TextField(blank=True, default='')

    def __str__(self):
        descricao = self.produto.descricao if self.produto_id else 'SEM PRODUTO'
        identificador = self.numero_serie or self.patrimonio or self.codigo
        return f"{identificador} - {descricao}"

    def save(self, *args, **kwargs):
        self.numero_serie = (self.numero_serie or '').strip().upper() or None
        self.patrimonio = (self.patrimonio or '').strip().upper() or None
        self.imei_1 = (self.imei_1 or '').strip() or None
        self.imei_2 = (self.imei_2 or '').strip() or None
        self.observacao_operacional = (
            self.observacao_operacional or ''
        ).strip()
        if self._state.adding and self.produto_id and self.preco_referencia is None:
            from compras.models import CatalogoProdutoEmpresa

            produto = Produto.objects.only(
                'preco_referencia', 'preco_origem', 'preco_fornecedor_id',
            ).get(pk=self.produto_id)
            catalogo = None
            if self.regional_id:
                empresa_id = Base.objects.only('empresa_id').get(
                    pk=self.regional_id,
                ).empresa_id
                catalogo = CatalogoProdutoEmpresa.objects.filter(
                    empresa_id=empresa_id,
                    produto_id=self.produto_id,
                    ativo=True,
                ).only(
                    'preco_referencia', 'preco_origem', 'preco_fornecedor_id',
                ).first()
            referencia = (
                catalogo.preco_referencia
                if catalogo is not None
                else produto.preco_referencia
            )
            origem = catalogo.preco_origem if catalogo is not None else produto.preco_origem
            fornecedor_id = (
                catalogo.preco_fornecedor_id
                if catalogo is not None
                else produto.preco_fornecedor_id
            )
            self.preco_referencia = referencia
            if referencia is not None:
                self.origem_valor = (
                    origem
                    if origem in Equipamento.OrigemValor.values
                    else Equipamento.OrigemValor.INFORMADO_COMPRAS
                )
                self.fornecedor_id = self.fornecedor_id or fornecedor_id
        if not self.codigo:
            ultimo = Equipamento.objects.order_by('-id').first()
            proximo = (ultimo.id + 1) if ultimo else 1
            self.codigo = f"EQP-{proximo:06d}"
        super().save(*args, **kwargs)

# ---------------- EMPRÉSTIMO ----------------
class Emprestimo(models.Model):
    class Status(models.TextChoices):
        AGUARDANDO_RECEBIMENTO = 'AGUARDANDO_RECEBIMENTO', _('Aguardando recebimento')
        EMPRESTADO = 'EMPRESTADO', _('Emprestado')
        AGUARDANDO_DEVOLUCAO = (
            'AGUARDANDO_CONFIRMACAO_DEVOLUCAO',
            _('Aguardando confirmação da devolução'),
        )
        FINALIZADO = 'FINALIZADO', _('Finalizado')
        CANCELADO = 'CANCELADO', _('Cancelado')

    STATUS = Status.choices

    protocolo = models.CharField(max_length=20, unique=True)
    grupo = models.ForeignKey(GrupoRegional, on_delete=models.PROTECT)
    regional_origem = models.ForeignKey(Base, related_name='emprestimos_saida', on_delete=models.PROTECT)
    regional_destino = models.ForeignKey(Base, related_name='emprestimos_entrada', on_delete=models.PROTECT)
    solicitado_por = models.ForeignKey(User, on_delete=models.PROTECT)
    aprovado_por = models.ForeignKey(User, null=True, blank=True, related_name='emprestimos_aprovados', on_delete=models.SET_NULL)
    motivo = models.TextField()
    data_emprestimo = models.DateField()
    data_prevista_devolucao = models.DateField()
    data_devolucao = models.DateField(null=True, blank=True)
    status = models.CharField(
        max_length=35,
        choices=Status.choices,
        default=Status.AGUARDANDO_RECEBIMENTO,
    )
    confirmado_recebimento = models.BooleanField(default=False)
    confirmado_devolucao = models.BooleanField(default=False)
    codigo_rastreio_envio = models.CharField(max_length=100, blank=True)
    codigo_rastreio_devolucao = models.CharField(max_length=100, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    @property
    def url_rastreio_envio(self):
        return _url_rastreamento_correios(self.codigo_rastreio_envio)

    @property
    def url_rastreio_devolucao(self):
        return _url_rastreamento_correios(self.codigo_rastreio_devolucao)

    @property
    def esta_atrasado(self):
        return (
                self.status not in ['FINALIZADO', 'CANCELADO']
                and self.data_prevista_devolucao
                and timezone.localdate() > self.data_prevista_devolucao
        )

    class Meta:
        ordering = ['-criado_em']

    def __str__(self):
        return self.protocolo

class ItemEmprestimo(models.Model):
    class Status(models.TextChoices):
        RESERVADO = 'RESERVADO', _('Reservado')
        ENVIADO = 'ENVIADO', _('Enviado')
        RECEBIDO = 'RECEBIDO', _('Recebido')
        DEVOLVIDO = 'DEVOLVIDO', _('Devolvido')
        DIVERGENCIA = 'DIVERGENCIA', _('Divergência')

    STATUS = Status.choices

    emprestimo = models.ForeignKey(Emprestimo, related_name='itens', on_delete=models.CASCADE)
    equipamento = models.ForeignKey(Equipamento, on_delete=models.PROTECT)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.RESERVADO,
    )
    observacao = models.TextField(blank=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    quantidade = models.PositiveIntegerField(default=1)

    def __str__(self):
        return f'{self.emprestimo} - {self.equipamento}'

# ---------------- TRANSFERENCIA ----------------
class Solicitacao(models.Model):
    STATUS = [
        ('PENDENTE', _('Pendente')),
        ('APROVADO', _('Aprovado')),
        ('REJEITADO', _('Rejeitado')),
        ('EM_TRANSFERENCIA', _('Em Transferência')),
        ('FINALIZADO', _('Finalizado')),
    ]

    #produto = models.ForeignKey(Produto, on_delete=models.CASCADE)
    #quantidade = models.IntegerField()
    motivo = models.TextField()
    regional_solicitante = models.ForeignKey(Base, on_delete=models.CASCADE)
    status = models.CharField(max_length=40, choices=STATUS, default='PENDENTE')
    criado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    aprovado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='aprovacoes')
    regional_origem = models.ForeignKey(Base, null=True, blank=True, on_delete=models.SET_NULL, related_name='origens')
    criado_em = models.DateTimeField(auto_now_add=True)
    data_aprovacao = models.DateTimeField(null=True, blank=True)
    motivo_recusa = models.TextField(blank=True, null=True)
    recusado_por = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='recusas_solicitacao')
    data_recusa = models.DateTimeField(null=True, blank=True)

class SolicitacaoItem(models.Model):
    class Meta:
        db_table = 'estoque_itemsolicitacao'

    solicitacao = models.ForeignKey('Solicitacao', on_delete=models.CASCADE, related_name='itens')
    categoria = models.CharField(max_length=100, db_index=True)
    quantidade = models.PositiveIntegerField()
    atendido = models.PositiveIntegerField(default=0, db_column="quantidade_atendida", db_index=True)

    @property
    def pendente(self):
        return self.quantidade - self.atendido

class AlocacaoSolicitacaoItem(models.Model):
    item = models.ForeignKey(SolicitacaoItem, on_delete=models.CASCADE, related_name='alocacoes')
    regional_origem = models.ForeignKey('Base', on_delete=models.CASCADE)
    quantidade = models.PositiveIntegerField()
    criado_em = models.DateTimeField(auto_now_add=True)
    equipamentos = models.ManyToManyField('Equipamento', through='AlocacaoEquipamento', blank=True)
    produto = models.ForeignKey('Produto', on_delete=models.CASCADE)

class AlocacaoEquipamento(models.Model):
    alocacao = models.ForeignKey(AlocacaoSolicitacaoItem, on_delete=models.CASCADE, related_name='itens_fisicos')
    equipamento = models.ForeignKey('Equipamento', on_delete=models.CASCADE)
    selecionado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('alocacao', 'equipamento')

class Transferencia(models.Model):
    class Status(models.TextChoices):
        PENDENTE = 'PENDENTE', _('Pendente')
        EM_TRANSITO = 'EM_TRANSITO', _('Em trânsito')
        CONCLUIDA = 'CONCLUIDA', _('Concluída')
        CANCELADA = 'CANCELADA', _('Cancelada')

    class Origem(models.TextChoices):
        COMUM = 'COMUM', _('Transferência comum')
        SOLICITACAO = 'SOLICITACAO', _('Solicitação')
        AUDITORIA_DIVERGENCIA = 'AUDITORIA_DIVERGENCIA', _('Auditoria e divergência')
        DEVOLUCAO_EMPRESTIMO = 'DEVOLUCAO_EMPRESTIMO', _('Devolução de empréstimo')

    STATUS = Status.choices

#    equipamento = models.ForeignKey(Equipamento, null=True, blank=True, on_delete=models.SET_NULL)
    alocacao = models.ForeignKey(AlocacaoSolicitacaoItem,on_delete=models.SET_NULL, null=True, blank=True)
    solicitado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    regional_origem = models.ForeignKey(Base, on_delete=models.CASCADE, related_name='origem')
    regional_destino = models.ForeignKey(Base, on_delete=models.CASCADE, related_name='destino')
    status = models.CharField(max_length=40, choices=Status.choices, default=Status.PENDENTE)
    origem_fluxo = models.CharField(
        max_length=30,
        choices=Origem.choices,
        default=Origem.COMUM,
        db_index=True,
    )
    aprovacao_admin_dispensada = models.BooleanField(default=False)
    motivo_dispensa_aprovacao = models.TextField(blank=True)
    data_criacao = models.DateTimeField(auto_now_add=True)
    data_envio = models.DateTimeField(null=True, blank=True)
    data_recebimento = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    protocolo = models.CharField(max_length=50, unique=True)
    codigo_rastreio = models.CharField(max_length=100, blank=True)

    class Meta:
        permissions = [
            ('visualizar_transferencias', 'Pode visualizar transferências'),
            ('criar_transferencias', 'Pode criar transferências'),
            ('aprovar_transferencias', 'Pode aprovar transferências'),
            ('receber_transferencias', 'Pode receber transferências'),
            ('cancelar_transferencias', 'Pode cancelar transferências'),
        ]

    @property
    def url_rastreio(self):
        return _url_rastreamento_correios(self.codigo_rastreio)

    def dias(self):
        from django.utils import timezone
        return (timezone.now() - self.created_at).days

    def enviar(self, codigo_rastreio=''):
        if self.status != self.Status.PENDENTE:
            raise ValueError("Só pode enviar se estiver pendente")

        self.status = self.Status.EM_TRANSITO
        self.data_envio = timezone.now()
        self.codigo_rastreio = (codigo_rastreio or '').strip()
        self.save(update_fields=['status', 'data_envio', 'codigo_rastreio', 'updated_at'])

        usuarios = User.objects.filter(
            perfil__regionais=self.regional_destino
        )

        for user in usuarios:
            Notificacao.objects.get_or_create(
                usuario=user,
                transferencia=self,
                tipo='TRANSFERENCIA',
                evento='EM_TRANSFERENCIA',
                defaults={
                    'mensagem': f"Nova transferência recebida de {self.regional_origem.nome}",
                    'link': f"/transferencias/{self.id}/"
                }
            )

    @transaction.atomic
    def receber(self, usuario=None):
        if self.status != self.Status.EM_TRANSITO:
            raise ValueError("Só pode receber se estiver enviado")

        self.status = self.Status.CONCLUIDA
        self.data_recebimento = timezone.now()
        self.save()

        itens = list(self.itens.select_related('equipamento'))
        equipamentos = []
        for item in itens:
            if item.equipamento_id:
                if item.equipamento.vinculos_linha_movel.filter(
                    fim_em__isnull=True,
                ).exists():
                    if usuario is None:
                        raise ValidationError(
                            'Informe o usuário responsável para receber equipamento com linha móvel.'
                        )
                    from estoque.services.linhas_moveis_service import LinhasMoveisService

                    LinhasMoveisService.preparar_transferencia_base(
                        usuario=usuario,
                        equipamento=item.equipamento,
                        nova_base=self.regional_destino,
                    )
                item.equipamento.regional = self.regional_destino
                item.equipamento.status = 'ATIVO'
                equipamentos.append(item.equipamento)
        if equipamentos:
            Equipamento.objects.bulk_update(equipamentos, ['regional', 'status'])
        self.itens.update(status='RECEBIDO')

    def cancelar(self):
        if self.status == self.Status.CONCLUIDA:
            raise ValueError(_("Transferência concluída não pode ser cancelada."))
        if self.status != self.Status.PENDENTE:
            raise ValueError(_("Somente transferências pendentes podem ser canceladas."))
        self.status = self.Status.CANCELADA
        self.save(update_fields=['status'])

class TransferenciaItem(models.Model):

    transferencia = models.ForeignKey(Transferencia, on_delete=models.CASCADE, related_name='itens')
    equipamento = models.ForeignKey(Equipamento, on_delete=models.CASCADE, null=True, blank=True)
    status = models.CharField(max_length=20, default='SELECIONADO')

class DeclaracaoCorreios(models.Model):
    class TipoOperacao(models.TextChoices):
        TRANSFERENCIA = 'TRANSFERENCIA', _('Transferência')
        EMPRESTIMO = 'EMPRESTIMO', _('Empréstimo')

    class Status(models.TextChoices):
        RASCUNHO = 'RASCUNHO', _('Rascunho')
        EMITIDA = 'EMITIDA', _('Emitida')
        SUBSTITUIDA = 'SUBSTITUIDA', _('Substituída')
        CANCELADA = 'CANCELADA', _('Cancelada')

    tipo_operacao = models.CharField(max_length=20, choices=TipoOperacao.choices, db_index=True)
    transferencia = models.ForeignKey(
        Transferencia,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='declaracoes_correios',
    )
    emprestimo = models.ForeignKey(
        Emprestimo,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='declaracoes_correios',
    )
    versao = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RASCUNHO)
    remetente = models.JSONField(default=dict)
    destinatario = models.JSONField(default=dict)
    resumo_operacao = models.JSONField(default=dict)
    quantidade_volumes = models.PositiveIntegerField(default=1)
    valor_total_declarado = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    peso_total_kg = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    observacoes = models.TextField(blank=True)
    arquivo = models.FileField(upload_to='declaracoes_correios/%Y/%m/', blank=True)
    hash_arquivo = models.CharField(max_length=64, blank=True)
    gerada_por = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='declaracoes_correios_geradas',
    )
    gerada_em = models.DateTimeField(auto_now_add=True)
    substituida_por = models.OneToOneField(
        'self',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='substitui',
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(transferencia__isnull=False, emprestimo__isnull=True)
                    | Q(transferencia__isnull=True, emprestimo__isnull=False)
                ),
                name='ck_declaracao_exatamente_uma_operacao',
            ),
            models.UniqueConstraint(
                fields=['transferencia', 'versao'],
                condition=Q(transferencia__isnull=False),
                name='uq_declaracao_transferencia_versao',
            ),
            models.UniqueConstraint(
                fields=['emprestimo', 'versao'],
                condition=Q(emprestimo__isnull=False),
                name='uq_declaracao_emprestimo_versao',
            ),
        ]

    def clean(self):
        super().clean()
        if bool(self.transferencia_id) == bool(self.emprestimo_id):
            raise ValidationError(_('Informe exatamente uma operação.'))
        tipo_esperado = (
            self.TipoOperacao.TRANSFERENCIA
            if self.transferencia_id
            else self.TipoOperacao.EMPRESTIMO
        )
        if self.tipo_operacao != tipo_esperado:
            raise ValidationError({'tipo_operacao': _('Tipo incompatível com a operação informada.')})

class DeclaracaoCorreiosItem(models.Model):
    declaracao = models.ForeignKey(
        DeclaracaoCorreios,
        on_delete=models.CASCADE,
        related_name='itens',
    )
    equipamento = models.ForeignKey(Equipamento, null=True, blank=True, on_delete=models.PROTECT)
    descricao = models.CharField(max_length=255)
    quantidade = models.PositiveIntegerField(default=1)
    valor_unitario = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    patrimonio = models.CharField(max_length=100, blank=True)
    numero_serie = models.CharField(max_length=150, blank=True)
    ordem = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['ordem', 'id']

class Notificacao(models.Model):

    TIPOS = [
        ('SOLICITACAO', _('Solicitação')),
        ('TRANSFERENCIA', _('Transferência')),
    ]

    EVENTOS = [
        ('CRIADA', _('Criada')),
        ('APROVADA', _('Aprovada')),
        ('REJEITADA', _('Rejeitada')),
        ('EM_TRANSFERENCIA', _('Em transferência')),
        ('RECEBIDA', _('Recebida')),
    ]

    transferencia = models.ForeignKey(Transferencia, null=True, blank=True, on_delete=models.CASCADE)
    solicitacao = models.ForeignKey(Solicitacao, null=True, blank=True, on_delete=models.SET_NULL)
    usuario = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True)
    tipo = models.CharField(max_length=20, choices=TIPOS)
    evento = models.CharField(max_length=30, choices=EVENTOS)
    mensagem = models.CharField(max_length=255)
    lida = models.BooleanField(default=False)
    criado_em = models.DateTimeField(auto_now_add=True)
    link = models.CharField(max_length=255, null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['usuario', 'tipo', 'evento', 'transferencia', 'solicitacao'],
                name='unique_notificacao_evento_transferencia'
            )
        ]

    def save(self, *args, **kwargs):
        if self.transferencia:
            existente = Notificacao.objects.filter(
                usuario=self.usuario,
                tipo=self.tipo,
                evento=self.evento,
                transferencia=self.transferencia
            ).first()

            if existente:
                return existente

        super().save(*args, **kwargs)

class PedidoTransferencia(models.Model):

    solicitacao = models.ForeignKey(Solicitacao, on_delete=models.CASCADE)
    regional_origem = models.ForeignKey(Base, on_delete=models.CASCADE, related_name='pedidos_origem')
    regional_destino = models.ForeignKey(Base, on_delete=models.CASCADE, related_name='pedidos_destino')
    criado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    status = models.CharField(max_length=20, default='ABERTO')

class PedidoItem(models.Model):

    pedido = models.ForeignKey(PedidoTransferencia, related_name='itens', on_delete=models.CASCADE)
    produto = models.ForeignKey(Produto, on_delete=models.CASCADE)
    quantidade = models.IntegerField()

class TransferRequest(models.Model):

    STATUS = [
        ('ABERTO', 'Aberto'),
        ('ENVIADO', 'Enviado para origem'),
        ('EXECUTANDO', 'Em execução'),
        ('FINALIZADO', 'Finalizado'),
    ]

    solicitacao = models.ForeignKey(Solicitacao, on_delete=models.CASCADE)
    categoria = models.CharField(max_length=50)
    quantidade = models.PositiveIntegerField()
    regional_origem = models.ForeignKey(Base, related_name='requests_origem', on_delete=models.CASCADE)
    regional_destino = models.ForeignKey(Base, related_name='requests_destino', on_delete=models.CASCADE)
    status = models.CharField(max_length=20, default='ABERTO')
    criado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    criado_em = models.DateTimeField(auto_now_add=True)

class DivergenciaTransferencia(models.Model):

    transferencia = models.ForeignKey(Transferencia, on_delete=models.CASCADE)
    item = models.ForeignKey(TransferenciaItem, on_delete=models.CASCADE)
    equipamento_enviado = models.ForeignKey(Equipamento, on_delete=models.PROTECT, related_name='divergencias_enviadas')
    serie_recebida = models.CharField(max_length=100, blank=True)
    patrimonio_recebido = models.CharField(max_length=100, blank=True)
    observacao = models.TextField()
    criado_em = models.DateTimeField(auto_now_add=True)
    resolvida = models.BooleanField(default=False)

class PendenciaTransferencia(models.Model):

    STATUS = [
        ('ABERTA', 'Aberta'),
        ('EM_ANALISE', 'Em análise'),
        ('RESOLVIDA', 'Resolvida'),
    ]

    TIPO = [
        ('DIVERGENCIA', 'Divergência'),
        ('NAO_RECEBIDO', 'Não recebido'),
    ]

    transferencia = models.ForeignKey(Transferencia, on_delete=models.CASCADE, related_name='pendencias')
    item = models.ForeignKey(TransferenciaItem, on_delete=models.CASCADE, related_name='pendencias')
    tipo = models.CharField(max_length=30, choices=TIPO)
    patrimonio_esperado = models.CharField(max_length=100, blank=True)
    serie_esperada = models.CharField(max_length=150, blank=True)
    patrimonio_recebido = models.CharField(max_length=100, blank=True)
    serie_recebida = models.CharField(max_length=150, blank=True)
    descricao = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS, default='ABERTA')
    criado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    resolvido_em = models.DateTimeField(null=True, blank=True)
    equipamento = models.ForeignKey(Equipamento, on_delete=models.PROTECT)
    motivo = models.CharField(max_length=50)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-criado_em']

    def __str__(self):
        return (
            f'{self.transferencia.protocolo} - '
            f'{self.tipo}'
        )

# ---------------- SICK ----------------
class StatusEquipamento(models.TextChoices):
    ATIVO = 'ATIVO', _('Ativo')
    SICK = 'SICK', _('SICK')
    MANUTENCAO = 'MANUTENCAO', _('Manutenção')
    SUCATA= 'SUCATA', _('Sucata')
    INATIVO = 'INATIVO', _('Inativo')

class Sick(models.Model):
    class TipoDestino(models.TextChoices):
        MATRIZ = 'MATRIZ', _('Matriz')
        TERCEIRIZADA = 'TERCEIRIZADA', _('Manutenção terceirizada')

    class Etapa(models.TextChoices):
        IDENTIFICADO = 'IDENTIFICADO', _('Identificado na base')
        EM_TRANSITO = 'EM_TRANSITO', _('Em trânsito para manutenção')
        RECEBIDO = 'RECEBIDO', _('Recebido pela manutenção')
        EM_AVALIACAO = 'EM_AVALIACAO', _('Em avaliação técnica')
        EM_MANUTENCAO = 'EM_MANUTENCAO', _('Em manutenção')
        AGUARDANDO_RETORNO = 'AGUARDANDO_RETORNO', _('Aguardando retorno para a base')
        FINALIZADO = 'FINALIZADO', _('Finalizado')

    equipamento = models.ForeignKey(
        Equipamento,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='sicks',
    )
    ativo_insumo = models.ForeignKey(
        'insumos.AtivoInsumoIndividualizado',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='sicks',
    )
    base_origem = models.ForeignKey(
        Base,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='sicks_originados',
    )
    tipo_destino = models.CharField(
        max_length=20,
        choices=TipoDestino.choices,
        blank=True,
        db_index=True,
    )
    categoria = models.CharField(max_length=100)
    motivo = models.TextField(blank=True, null=True)
    previsao_retorno = models.DateField(null=True, blank=True)
    data_ocorrencia = models.DateTimeField(auto_now_add=True, db_index=True)
    data_resolucao = models.DateTimeField(null=True, blank=True)
    resolvido_por = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    ativo = models.BooleanField(default=True, db_index=True)
    descricao = models.TextField(null=True, blank=True)
    status_final = models.CharField(max_length=40, choices=StatusEquipamento.choices, null=True, blank=True)
    observacao_resolucao = models.TextField(null=True, blank=True)
    etapa = models.CharField(
        max_length=30,
        choices=Etapa.choices,
        default=Etapa.IDENTIFICADO,
        db_index=True,
    )
    enviado_manutencao_em = models.DateTimeField(null=True, blank=True)
    enviado_manutencao_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='sicks_enviados_manutencao',
    )
    recebido_manutencao_em = models.DateTimeField(null=True, blank=True)
    recebido_manutencao_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='sicks_recebidos_manutencao',
    )
    avaliacao_iniciada_em = models.DateTimeField(null=True, blank=True)
    avaliacao_iniciada_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='sicks_avaliados',
    )
    manutencao_iniciada_em = models.DateTimeField(null=True, blank=True)
    manutencao_iniciada_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='sicks_manutencao_iniciada',
    )
    manutencao_concluida_em = models.DateTimeField(null=True, blank=True)
    manutencao_concluida_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='sicks_manutencao_concluida',
    )
    retorno_confirmado_em = models.DateTimeField(null=True, blank=True)
    retorno_confirmado_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='sicks_retorno_confirmado',
    )
    destino_manutencao = models.CharField(max_length=255, blank=True)
    protocolo_envio = models.CharField(max_length=100, blank=True)
    codigo_rastreio_envio = models.CharField(max_length=100, blank=True)
    codigo_rastreio_retorno = models.CharField(max_length=100, blank=True)
    transportadora_ou_portador = models.CharField(max_length=255, blank=True)
    causa_identificada = models.TextField(blank=True)
    diagnostico = models.TextField(blank=True)
    solucao_aplicada = models.TextField(blank=True)
    resultado_manutencao = models.TextField(blank=True)
    apto_retorno = models.BooleanField(null=True, blank=True)
    observacao_tecnica = models.TextField(blank=True)

    @property
    def url_rastreio_envio(self):
        return _url_rastreamento_correios(self.codigo_rastreio_envio)

    @property
    def url_rastreio_retorno(self):
        return _url_rastreamento_correios(self.codigo_rastreio_retorno)

    @property
    def alvo(self):
        return self.equipamento or self.ativo_insumo

    @property
    def base_alvo(self):
        if self.equipamento_id:
            return self.equipamento.regional
        return self.ativo_insumo.base if self.ativo_insumo_id else None

    @property
    def empresa_alvo(self):
        base = self.base_alvo
        return base.empresa if base else None

    @property
    def identificacao_alvo(self):
        if self.equipamento_id:
            return (
                self.equipamento.patrimonio
                or self.equipamento.numero_serie
                or self.equipamento.codigo
            )
        return self.ativo_insumo.patrimonio if self.ativo_insumo_id else ''

    @property
    def descricao_alvo(self):
        if self.equipamento_id:
            produto = self.equipamento.produto
            return produto.descricao if produto else self.equipamento.codigo
        return self.ativo_insumo.insumo.descricao if self.ativo_insumo_id else ''

    @property
    def tipo_alvo(self):
        return 'EQUIPAMENTO' if self.equipamento_id else 'INSUMO_REUTILIZAVEL'

    def clean(self):
        super().clean()
        if bool(self.equipamento_id) == bool(self.ativo_insumo_id):
            raise ValidationError(
                'Informe exatamente um alvo para o SICK: equipamento ou unidade reutilizável.'
            )
        if self.base_origem_id and self.base_alvo:
            if self.base_origem_id != self.base_alvo.pk:
                raise ValidationError(
                    {'base_origem': 'A base de origem deve ser a mesma do ativo.'}
                )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(equipamento__isnull=False, ativo_insumo__isnull=True)
                    | Q(equipamento__isnull=True, ativo_insumo__isnull=False)
                ),
                name='sick_exatamente_um_alvo',
            ),
            models.UniqueConstraint(
                fields=('ativo_insumo',),
                condition=Q(ativo=True, ativo_insumo__isnull=False),
                name='sick_ativo_insumo_aberto_uq',
            ),
        ]
        permissions = [
            ('enviar_equipamento_manutencao', 'Pode enviar equipamento para manutenção'),
            ('receber_equipamento_manutencao', 'Pode confirmar recebimento na manutenção'),
            ('avaliar_equipamento_sick', 'Pode avaliar equipamento SICK'),
            ('iniciar_manutencao_equipamento', 'Pode iniciar manutenção'),
            ('concluir_manutencao_equipamento', 'Pode concluir manutenção'),
            ('confirmar_retorno_equipamento', 'Pode confirmar retorno do equipamento'),
            ('corrigir_fluxo_sick', 'Pode corrigir etapas do fluxo SICK'),
        ]

# ---------------- LINHAS MÓVEIS ----------------
class OperadoraMovel(models.Model):
    empresa = models.ForeignKey(
        Empresa,
        on_delete=models.CASCADE,
        related_name='operadoras_moveis',
    )
    nome = models.CharField(max_length=100)
    codigo = models.SlugField(max_length=40)
    ativa = models.BooleanField(default=True, db_index=True)
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Operadora móvel'
        verbose_name_plural = 'Operadoras móveis'
        ordering = ('empresa__nome', 'nome')
        constraints = [
            models.UniqueConstraint(
                fields=('empresa', 'codigo'),
                name='operadora_movel_empresa_codigo_unico',
            ),
            models.UniqueConstraint(
                fields=('empresa', 'nome'),
                name='operadora_movel_empresa_nome_unico',
            ),
        ]

    def save(self, *args, **kwargs):
        self.nome = (self.nome or '').strip()
        self.codigo = slugify(self.codigo or self.nome)
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.empresa} | {self.nome}'

class LinhaMovel(models.Model):
    class Status(models.TextChoices):
        DISPONIVEL = 'DISPONIVEL', 'Disponível'
        EM_USO = 'EM_USO', 'Em uso'
        SUSPENSA = 'SUSPENSA', 'Suspensa'
        INATIVA = 'INATIVA', 'Inativa'

    empresa = models.ForeignKey(
        Empresa,
        on_delete=models.PROTECT,
        related_name='linhas_moveis',
    )
    base = models.ForeignKey(
        Base,
        on_delete=models.PROTECT,
        related_name='linhas_moveis',
    )
    numero_normalizado = models.CharField(
        max_length=20,
        validators=[
            RegexValidator(
                regex=r'^\+[1-9]\d{7,14}$',
                message='Informe o número no formato internacional E.164.',
            ),
        ],
    )
    operadora = models.ForeignKey(
        OperadoraMovel,
        on_delete=models.PROTECT,
        related_name='linhas_moveis',
    )
    usuario_responsavel = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='linhas_moveis_sob_responsabilidade',
        verbose_name='Usuário responsável',
    )
    responsavel_nome = models.CharField(
        max_length=150,
        blank=True,
        default='',
        verbose_name='Colaborador responsável sem acesso',
    )
    iccid = models.CharField(
        max_length=22,
        blank=True,
        default='',
        validators=[
            RegexValidator(
                regex=r'^\d{18,22}$',
                message='O ICCID deve conter de 18 a 22 dígitos.',
            ),
        ],
    )
    status = models.CharField(
        max_length=15,
        choices=Status.choices,
        default=Status.DISPONIVEL,
        db_index=True,
    )
    observacao = models.TextField(blank=True, default='')
    ativada_em = models.DateTimeField(null=True, blank=True)
    inativada_em = models.DateTimeField(null=True, blank=True)
    criado_por = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='linhas_moveis_criadas',
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Linha móvel'
        verbose_name_plural = 'Linhas móveis'
        ordering = ('empresa__nome', 'numero_normalizado')
        permissions = [
            ('visualizar_linhas_moveis', 'Pode visualizar linhas móveis'),
            ('gerenciar_linhas_moveis', 'Pode gerenciar linhas móveis'),
            ('vincular_linhas_moveis', 'Pode vincular linhas móveis'),
            (
                'visualizar_credenciais_linhas_moveis',
                'Pode visualizar credenciais de linhas móveis',
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=('empresa', 'numero_normalizado'),
                name='linha_movel_empresa_numero_unico',
            ),
            models.UniqueConstraint(
                fields=('empresa', 'iccid'),
                condition=~Q(iccid=''),
                name='linha_movel_empresa_iccid_unico',
            ),
            models.CheckConstraint(
                condition=Q(status__in=('DISPONIVEL', 'EM_USO', 'SUSPENSA', 'INATIVA')),
                name='linha_movel_status_valido',
            ),
        ]
        indexes = [
            models.Index(
                fields=('empresa', 'base', 'status'),
                name='linha_movel_escopo_status_idx',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.base_id and self.empresa_id and self.base.empresa_id != self.empresa_id:
            errors['base'] = 'A Base deve pertencer à mesma empresa da linha.'
        if (
            self.operadora_id
            and self.empresa_id
            and self.operadora.empresa_id != self.empresa_id
        ):
            errors['operadora'] = 'A operadora deve pertencer à mesma empresa da linha.'
        if self.usuario_responsavel_id:
            usuario = self.usuario_responsavel
            if not usuario.is_active or usuario.is_superuser:
                errors['usuario_responsavel'] = (
                    'Selecione um usuário ativo do sistema.'
                )
        if self.usuario_responsavel_id and (self.responsavel_nome or '').strip():
            errors['responsavel_nome'] = (
                'Escolha um usuário do sistema ou informe um colaborador sem acesso, não ambos.'
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.numero_normalizado = (self.numero_normalizado or '').strip()
        self.iccid = (self.iccid or '').strip()
        self.responsavel_nome = (self.responsavel_nome or '').strip()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.numero_normalizado

    @property
    def numero_formatado(self):
        digitos = ''.join(caractere for caractere in self.numero_normalizado if caractere.isdigit())
        if digitos.startswith('55'):
            nacional = digitos[2:]
            if len(nacional) == 11:
                return f'({nacional[:2]}) {nacional[2:7]}-{nacional[7:]}'
            if len(nacional) == 10:
                return f'({nacional[:2]}) {nacional[2:6]}-{nacional[6:]}'
        return self.numero_normalizado

class CredencialLinhaMovel(models.Model):
    linha = models.OneToOneField(
        LinhaMovel,
        on_delete=models.PROTECT,
        related_name='credencial_protegida',
    )
    conteudo_criptografado = models.TextField()
    chave_id = models.CharField(max_length=50)
    campos_configurados = models.JSONField(default=list, blank=True)
    atualizado_por = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='credenciais_linhas_moveis_atualizadas',
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Credencial protegida de linha móvel'
        verbose_name_plural = 'Credenciais protegidas de linhas móveis'

    def clean(self):
        super().clean()
        permitidos = {'pin', 'pin2', 'puk', 'puk2'}
        if (
            not isinstance(self.campos_configurados, list)
            or any(campo not in permitidos for campo in self.campos_configurados)
            or len(self.campos_configurados) != len(set(self.campos_configurados))
        ):
            raise ValidationError({
                'campos_configurados': 'A lista de credenciais configuradas é inválida.',
            })
        if not self.conteudo_criptografado or not self.chave_id:
            raise ValidationError('A credencial deve possuir conteúdo criptografado e chave identificada.')

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'Credencial protegida da linha {self.linha_id}'

class VinculoLinhaEquipamento(models.Model):
    linha = models.ForeignKey(
        LinhaMovel,
        on_delete=models.PROTECT,
        related_name='vinculos_equipamento',
    )
    equipamento = models.ForeignKey(
        Equipamento,
        on_delete=models.PROTECT,
        related_name='vinculos_linha_movel',
    )
    inicio_em = models.DateTimeField(default=timezone.now, db_index=True)
    fim_em = models.DateTimeField(null=True, blank=True, db_index=True)
    motivo_fim = models.TextField(blank=True, default='')
    vinculado_por = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='vinculos_linha_realizados',
    )
    desvinculado_por = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='desvinculos_linha_realizados',
    )
    criado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Vínculo entre linha e equipamento'
        verbose_name_plural = 'Vínculos entre linhas e equipamentos'
        ordering = ('-inicio_em', '-id')
        constraints = [
            models.UniqueConstraint(
                fields=('linha',),
                condition=Q(fim_em__isnull=True),
                name='vinculo_linha_ativo_unico',
            ),
            models.UniqueConstraint(
                fields=('equipamento',),
                condition=Q(fim_em__isnull=True),
                name='vinculo_equipamento_ativo_unico',
            ),
            models.CheckConstraint(
                condition=Q(fim_em__isnull=True) | Q(fim_em__gte=models.F('inicio_em')),
                name='vinculo_linha_periodo_valido',
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        if self.fim_em and self.inicio_em and self.fim_em < self.inicio_em:
            errors['fim_em'] = 'O término não pode ser anterior ao início.'
        if self.linha_id and self.equipamento_id:
            empresa_equipamento_id = self.equipamento.regional.empresa_id
            if self.linha.empresa_id != empresa_equipamento_id:
                errors['equipamento'] = 'A linha e o equipamento devem pertencer à mesma empresa.'
            elif self.linha.base_id != self.equipamento.regional_id:
                errors['equipamento'] = 'A linha e o equipamento devem estar na mesma Base.'
            elif self.equipamento.produto_id:
                from compras.models import CapacidadeCatalogoProdutoEmpresa

                elegivel = CapacidadeCatalogoProdutoEmpresa.objects.filter(
                    catalogo__empresa_id=self.linha.empresa_id,
                    catalogo__produto_id=self.equipamento.produto_id,
                    catalogo__ativo=True,
                    codigo=CapacidadeCatalogoProdutoEmpresa.CONECTIVIDADE_MOVEL,
                    ativa=True,
                ).exists()
                if not elegivel:
                    errors['equipamento'] = (
                        'O produto não possui conectividade móvel ativa nesta empresa.'
                    )
            else:
                errors['equipamento'] = 'O equipamento deve possuir um produto elegível.'
            if self.fim_em is None and self.linha.status in (
                LinhaMovel.Status.SUSPENSA,
                LinhaMovel.Status.INATIVA,
            ):
                errors['linha'] = 'Uma linha suspensa ou inativa não pode iniciar vínculo.'
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    @property
    def ativo(self):
        return self.fim_em is None

    def __str__(self):
        return f'{self.linha} -> {self.equipamento}'

class HistoricoLinhaMovel(models.Model):
    class Evento(models.TextChoices):
        CADASTRO = 'CADASTRO', 'Cadastro'
        ALTERACAO = 'ALTERACAO', 'Alteração'
        ATIVACAO = 'ATIVACAO', 'Ativação'
        INATIVACAO = 'INATIVACAO', 'Inativação'
        VINCULO = 'VINCULO', 'Vínculo'
        DESVINCULO = 'DESVINCULO', 'Desvínculo'
        TROCA = 'TROCA', 'Troca'

    empresa = models.ForeignKey(
        Empresa,
        on_delete=models.PROTECT,
        related_name='historicos_linhas_moveis',
    )
    linha = models.ForeignKey(
        LinhaMovel,
        on_delete=models.PROTECT,
        related_name='historico',
    )
    evento = models.CharField(max_length=15, choices=Evento.choices, db_index=True)
    autor = models.ForeignKey(
        User,
        on_delete=models.PROTECT,
        related_name='historicos_linhas_moveis',
    )
    metadados = models.JSONField(default=dict, blank=True)
    criado_em = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Histórico de linha móvel'
        verbose_name_plural = 'Históricos de linhas móveis'
        ordering = ('-criado_em', '-id')
        constraints = [
            models.CheckConstraint(
                condition=Q(evento__in=(
                    'CADASTRO',
                    'ALTERACAO',
                    'ATIVACAO',
                    'INATIVACAO',
                    'VINCULO',
                    'DESVINCULO',
                    'TROCA',
                )),
                name='historico_linha_evento_valido',
            ),
        ]
        indexes = [
            models.Index(
                fields=('empresa', 'linha', 'criado_em'),
                name='hist_linha_escopo_data_idx',
            ),
        ]

    def clean(self):
        super().clean()
        def contem_credencial_sensivel(valor):
            if isinstance(valor, dict):
                for chave, item in valor.items():
                    chave_normalizada = ''.join(
                        caractere for caractere in str(chave).casefold()
                        if caractere.isalnum()
                    )
                    if chave_normalizada in {'pin', 'pin2', 'puk', 'puk2'}:
                        return True
                    if contem_credencial_sensivel(item):
                        return True
            elif isinstance(valor, (list, tuple)):
                return any(contem_credencial_sensivel(item) for item in valor)
            return False

        if self.linha_id and self.empresa_id and self.linha.empresa_id != self.empresa_id:
            raise ValidationError({
                'linha': 'O histórico deve pertencer à mesma empresa da linha.',
            })
        if contem_credencial_sensivel(self.metadados):
            raise ValidationError({
                'metadados': 'PIN e PUK não podem ser armazenados no histórico.',
            })

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.linha} | {self.evento}'

# ---------------- HISTORICO ----------------
class Historico(models.Model):
    TIPO_ACOES = [
        ('CRIACAO', _('Criação')),
        ('TRANSFERENCIA', _('Transferência')),
        ('STATUS', _('SICK')),
        ('EDICAO', _('Edição')),
        ('SICK', _('Marcado como SICK')),
        ('SICK_ATUALIZADO', _('SICK atualizado')),
        ('SICK_ENVIO_MANUTENCAO', _('Enviado para manutenção')),
        ('SICK_RECEBIMENTO_MANUTENCAO', _('Recebido pela manutenção')),
        ('SICK_AVALIACAO', _('Avaliação técnica iniciada')),
        ('MANUTENCAO_INICIADA', _('Manutenção iniciada')),
        ('MANUTENCAO_ATUALIZADA', _('Manutenção atualizada')),
        ('MANUTENCAO_CONCLUIDA', _('Manutenção concluída')),
        ('SICK_AGUARDANDO_RETORNO', _('Aguardando retorno')),
        ('SICK_RETORNO_CONFIRMADO', _('Retorno confirmado')),
        ('RESOLUCAO_SICK', _('SICK finalizado')),
        ('SICK_REABERTO', _('SICK reaberto')),
        ('AUDITORIA_LOCALIZADO', _('Localizado em auditoria')),
        ('AUDITORIA_DIVERGENCIA', _('Divergência de auditoria')),
        ('AUDITORIA_BASE_ATUALIZADA', _('Base atualizada por auditoria')),
        ('AUDITORIA_TRANSFERENCIA', _('Transferência criada por auditoria')),
        ('AUDITORIA_REGULARIZADA', _('Regularizado por auditoria')),
    ]

    equipamento = models.ForeignKey(Equipamento, on_delete=models.CASCADE)
    tipo_acao = models.CharField(max_length=50, choices=TIPO_ACOES)
    usuario = models.ForeignKey(User, on_delete=models.PROTECT)
    detalhes = models.JSONField(blank=True, null=True)
    data = models.DateTimeField(auto_now_add=True, db_index=True)

# ---------------- DESCRICAO ----------------
class Descricao(models.Model):
    descricao = models.CharField(max_length=255)

    def __str__(self):
        return self.descricao

# ---------------- ALERTA ----------------
class Alerta(models.Model):
    tipo = models.CharField(max_length=50)
    mensagem = models.TextField()
    resolvido = models.BooleanField(default=False)

# ---------------- MENSAGENS ----------------
class Comunicado(models.Model):

    TIPOS = [
        ('INFO', 'Informativo'),
        ('URGENTE', 'Urgente'),
        ('MANUTENCAO', 'Manutenção'),
        ('OPERACIONAL', 'Operacional'),
    ]

    titulo = models.CharField(max_length=150)
    mensagem = models.TextField()
    tipo = models.CharField(max_length=20, choices=TIPOS, default='INFO')
    criado_por = models.ForeignKey(User, on_delete=models.CASCADE)
    empresa = models.ForeignKey(Empresa, on_delete=models.CASCADE, null=True, blank=True)
    enviar_para_todos = models.BooleanField(default=False)
    usuarios = models.ManyToManyField(User, blank=True, related_name='comunicados')
    criado_em = models.DateTimeField(auto_now_add=True)
    ativo = models.BooleanField(default=True)
    expira_em = models.DateTimeField(null=True, blank=True)
    permitir_limpar = models.BooleanField(default=True)
    dados = models.JSONField(blank=True, null=True)
    url = models.CharField(max_length=500, blank=True)

    def expirado(self):
        from django.utils import timezone

        return (
            self.expira_em and
            timezone.now() >= self.expira_em
        )

    def save(self, *args, **kwargs):
        if not self.expira_em:
            from django.utils import timezone

            self.expira_em = timezone.now() + timedelta(days=30)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.titulo

class ComunicadoEntrega(models.Model):
    class Canal(models.TextChoices):
        SISTEMA = 'SISTEMA', _('Sistema')
        EMAIL = 'EMAIL', _('E-mail')
        WHATSAPP = 'WHATSAPP', _('WhatsApp')

    class Status(models.TextChoices):
        PENDENTE = 'PENDENTE', _('Pendente')
        PROCESSANDO = 'PROCESSANDO', _('Processando')
        ENVIADA = 'ENVIADA', _('Enviada')
        ENTREGUE = 'ENTREGUE', _('Entregue')
        LIDA = 'LIDA', _('Lida')
        FALHA = 'FALHA', _('Falha')
        CANCELADA = 'CANCELADA', _('Cancelada')
        IGNORADA = 'IGNORADA', _('Ignorada')

    comunicado = models.ForeignKey(Comunicado, on_delete=models.CASCADE, related_name='entregas')
    usuario = models.ForeignKey(User, on_delete=models.CASCADE, related_name='entregas_comunicados')
    canal = models.CharField(max_length=20, choices=Canal.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDENTE, db_index=True)
    destino = models.CharField(max_length=180)
    provedor = models.CharField(max_length=50, blank=True)
    template_codigo = models.CharField(max_length=100, blank=True)
    parametros = models.JSONField(default=dict, blank=True)
    provider_message_id = models.CharField(max_length=255, blank=True, db_index=True)
    provider_resposta = models.JSONField(default=dict, blank=True)
    idempotency_key = models.UUIDField(default=uuid.uuid4, unique=True)
    tentativas = models.PositiveIntegerField(default=0)
    proxima_tentativa_em = models.DateTimeField(null=True, blank=True, db_index=True)
    ultimo_erro = models.TextField(blank=True)
    criada_em = models.DateTimeField(auto_now_add=True)
    processada_em = models.DateTimeField(null=True, blank=True)
    enviada_em = models.DateTimeField(null=True, blank=True)
    entregue_em = models.DateTimeField(null=True, blank=True)
    lida_em = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['comunicado', 'usuario', 'canal'],
                name='uq_comunicado_usuario_canal',
            )
        ]
        indexes = [models.Index(fields=['canal', 'status', 'proxima_tentativa_em'])]

class ComunicadoArquivo(models.Model):

    comunicado = models.ForeignKey(Comunicado, on_delete=models.CASCADE, related_name='arquivos')
    arquivo = models.FileField(upload_to='comunicados/')
    enviado_em = models.DateTimeField(auto_now_add=True)

class ComunicadoLeitura(models.Model):

    comunicado = models.ForeignKey(Comunicado, on_delete=models.CASCADE, related_name='leituras')
    usuario = models.ForeignKey(User, on_delete=models.CASCADE)
    lido_em = models.DateTimeField(auto_now_add=True)

class ComunicadoOculto(models.Model):

    comunicado = models.ForeignKey(Comunicado, on_delete=models.CASCADE)
    usuario = models.ForeignKey(User, on_delete=models.CASCADE)
    ocultado_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('comunicado', 'usuario')

class Mensagem(models.Model):

    titulo = models.CharField(max_length=200)
    conteudo = models.TextField()
    enviado_por = models.ForeignKey(User, on_delete=models.CASCADE)
    enviado_em = models.DateTimeField(auto_now_add=True)

class MensagemDestino(models.Model):

    mensagem = models.ForeignKey(Mensagem, related_name='destinos', on_delete=models.CASCADE)
    usuario = models.ForeignKey(User, on_delete=models.CASCADE)
    lido = models.BooleanField(default=False)
    data_leitura = models.DateTimeField(null=True, blank=True)

class MensagemArquivo(models.Model):

    mensagem = models.ForeignKey(Mensagem, related_name='arquivos', on_delete=models.CASCADE)
    arquivo = models.FileField(upload_to='mensagens/')
    nome_original = models.CharField(max_length=255)

class VideoDocumentacao(models.Model):
    class Origem(models.TextChoices):
        INTERNO = 'INTERNO', 'Interno'
        FABRICANTE = 'FABRICANTE', 'Fabricante'

    titulo = models.CharField(max_length=200)
    descricao = models.TextField(blank=True)
    url = models.URLField(max_length=500)
    origem = models.CharField(max_length=20, choices=Origem.choices)
    produto_codigo = models.CharField(max_length=50, blank=True, db_index=True)
    categoria = models.CharField(max_length=100, blank=True)
    tags = models.CharField(max_length=500, blank=True)
    duracao = models.CharField(max_length=20, blank=True)
    publicado_em = models.DateField(null=True, blank=True)
    ativo = models.BooleanField(default=True)
    empresa = models.ForeignKey(
        Empresa,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='videos_documentacao',
        help_text='Vazio identifica documentação global legada da plataforma.',
    )
    criado_por = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='videos_documentacao_criados',
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-publicado_em', '-criado_em', 'titulo']
        permissions = [
            ('gerenciar_documentacao', 'Pode gerenciar a Central de Documentação'),
        ]
        verbose_name = 'vídeo de documentação'
        verbose_name_plural = 'vídeos de documentação'

    def __str__(self):
        return self.titulo

class ResolucaoDocumento(models.Model):
    class Idioma(models.TextChoices):
        PT_BR = 'pt-br', _('Português (Brasil)')
        ES = 'es', _('Espanhol')

    titulo = models.CharField(max_length=200)
    fabricante = models.CharField(max_length=120)
    modelo = models.CharField(max_length=120, db_index=True)
    categoria = models.CharField(max_length=100, default='Coletores')
    resumo = models.TextField(blank=True)
    tags = models.CharField(max_length=500, blank=True)
    idioma = models.CharField(
        max_length=10,
        choices=Idioma.choices,
        default=Idioma.PT_BR,
        verbose_name=_('Idioma do documento'),
    )
    arquivo = models.FileField(
        upload_to=resolucao_documento_upload_to,
        storage=resolucao_documento_storage,
        validators=[FileExtensionValidator(
            allowed_extensions=['pdf'],
            message='Envie um arquivo PDF.',
        )],
    )
    nome_original = models.CharField(max_length=255)
    ativo = models.BooleanField(default=True)
    empresa = models.ForeignKey(
        Empresa,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='resolucoes_documentacao',
        help_text='Vazio identifica documentação global legada da plataforma.',
    )
    criado_por = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='resolucoes_documentacao_criadas',
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['fabricante', 'modelo', 'titulo']
        verbose_name = 'relatório de resolução de problemas'
        verbose_name_plural = 'relatórios de resolução de problemas'

    def __str__(self):
        return f'{self.fabricante} {self.modelo} - {self.titulo}'

class DriverImpressora(models.Model):
    titulo = models.CharField(max_length=200, verbose_name=_('Título'))
    fabricante = models.CharField(max_length=120, verbose_name=_('Fabricante'))
    modelo = models.CharField(max_length=160, db_index=True, verbose_name=_('Modelo'))
    sistema_operacional = models.CharField(
        max_length=120,
        verbose_name=_('Sistema operacional'),
    )
    arquitetura = models.CharField(
        max_length=30,
        blank=True,
        verbose_name=_('Arquitetura'),
        help_text=_('Ex.: 64 bits, 32 bits ou universal.'),
    )
    versao = models.CharField(max_length=80, blank=True, verbose_name=_('Versão'))
    descricao = models.TextField(blank=True, verbose_name=_('Descrição'))
    instrucoes = models.TextField(
        blank=True,
        verbose_name=_('Instruções de instalação'),
    )
    arquivo = models.FileField(
        upload_to=driver_impressora_upload_to,
        storage=driver_impressora_storage,
        validators=[FileExtensionValidator(
            allowed_extensions=DRIVER_IMPRESSORA_EXTENSOES,
            message=_('Envie um driver nos formatos EXE, MSI, ZIP, RAR, CAB ou INF.'),
        ), validar_tamanho_driver_impressora],
        verbose_name=_('Arquivo do driver'),
    )
    nome_original = models.CharField(max_length=255)
    tamanho_bytes = models.PositiveBigIntegerField(default=0)
    ativo = models.BooleanField(default=True)
    empresa = models.ForeignKey(
        Empresa,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='drivers_impressora',
        help_text='Vazio identifica documentação global legada da plataforma.',
    )
    criado_por = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='drivers_impressora_criados',
    )
    criado_em = models.DateTimeField(auto_now_add=True)
    atualizado_em = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['fabricante', 'modelo', 'sistema_operacional', '-atualizado_em']
        verbose_name = _('driver de impressora')
        verbose_name_plural = _('drivers de impressoras')

    def __str__(self):
        return f'{self.fabricante} {self.modelo} - {self.sistema_operacional}'

@receiver([post_save, post_delete], sender=Equipamento)
def limpar_cache_estoque(sender, instance, **kwargs):
    cache_keys = [
        'views.decorators.cache.cache_page.*',
        f'estoque_regional_{instance.regional_id}',
        'estoque_kpis_gerais',
    ]
    for key in cache_keys:
        cache.delete(key)
