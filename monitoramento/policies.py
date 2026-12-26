from django.db.models import Q

from insumos.models import Inventario
from insumos.policies import InsumosTenantPolicy


class MonitoramentoPolicy:
    """Escopo do monitoramento apoiado integralmente na policy de inventários."""

    VIEW = InsumosTenantPolicy.VIEW
    EXPORT = InsumosTenantPolicy.EXPORT
    INVENTORIES = InsumosTenantPolicy.INVENTORIES

    @classmethod
    def inventarios(cls, user, queryset, *, action=VIEW):
        return InsumosTenantPolicy.inventories(user, queryset, action=action)

    @classmethod
    def bases(cls, user, *, action=VIEW):
        return InsumosTenantPolicy.bases(
            user,
            resource=cls.INVENTORIES,
            action=action,
        )

    @classmethod
    def agentes(cls, user, queryset, *, action=VIEW):
        bases = cls.bases(user, action=action)
        return queryset.filter(equipamento__regional__in=bases).distinct()

    @classmethod
    def identidades(cls, user, queryset, *, action=VIEW):
        inventarios = cls.inventarios(
            user,
            Inventario.objects.all(),
            action=action,
        )
        return queryset.filter(inventario__in=inventarios).distinct()

    @classmethod
    def ciclos(cls, user, queryset, *, action=VIEW):
        inventarios = cls.inventarios(
            user,
            Inventario.objects.all(),
            action=action,
        )
        return queryset.filter(inventario__in=inventarios).distinct()

    @classmethod
    def estados(cls, user, queryset, *, action=VIEW):
        inventarios = cls.inventarios(
            user,
            Inventario.objects.all(),
            action=action,
        )
        return queryset.filter(inventario__in=inventarios).distinct()

    @classmethod
    def eventos(cls, user, queryset, *, action=VIEW):
        """Inclui pendências somente pela base atual do agente autenticado."""
        inventarios = cls.inventarios(
            user,
            Inventario.objects.all(),
            action=action,
        )
        bases = cls.bases(user, action=action)
        return queryset.filter(
            Q(inventario__in=inventarios)
            | Q(decisao_vinculo__inventario__in=inventarios)
            | Q(
                inventario__isnull=True,
                decisao_vinculo__inventario__isnull=True,
                agente__equipamento__regional__in=bases,
            )
        ).distinct()

    @classmethod
    def decisoes(cls, user, queryset, *, action=VIEW):
        eventos = cls.eventos(
            user,
            queryset.model._meta.get_field('evento').related_model.objects.all(),
            action=action,
        )
        return queryset.filter(evento__in=eventos).distinct()

    @classmethod
    def auditorias_credencial(cls, user, queryset, *, action=VIEW):
        agentes = cls.agentes(
            user,
            queryset.model._meta.get_field('agente').related_model.objects.all(),
            action=action,
        )
        return queryset.filter(agente__in=agentes).distinct()

    @classmethod
    def auditorias(cls, user, queryset, *, action=VIEW):
        inventarios = cls.inventarios(
            user,
            Inventario.objects.all(),
            action=action,
        )
        return queryset.filter(ciclo__inventario__in=inventarios).distinct()

    @classmethod
    def ocorrencias(cls, user, queryset, *, action=VIEW):
        inventarios = cls.inventarios(user, Inventario.objects.all(), action=action)
        agentes = cls.agentes(
            user,
            queryset.model._meta.get_field('agente').related_model.objects.all(),
            action=action,
        )
        return queryset.filter(
            Q(inventario__in=inventarios)
            | Q(inventario__isnull=True, agente__in=agentes)
        ).distinct()

    @staticmethod
    def permite(user, permissao):
        return bool(
            getattr(user, 'is_authenticated', False)
            and (getattr(user, 'is_superuser', False) or user.has_perm(permissao))
        )
