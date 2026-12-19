from dataclasses import dataclass

from insumos.models import Inventario


@dataclass(frozen=True, slots=True)
class ResultadoVinculo:
    class Status:
        VINCULO_UNICO = 'VINCULO_UNICO'
        SEM_AGENDA = 'SEM_AGENDA'
        AMBIGUO = 'AMBIGUO'

    status: str
    inventario: Inventario | None = None
    candidatos: tuple[int, ...] = ()
    sequencia_consistente: bool | None = None
    referencia_independente: bool = False


def resolver_operacao(
    *, empresa_id, cliente_sigla, loja, data_operacional, tipo,
    sequencia_oxxo='', queryset=None,
):
    """Resolve somente vínculos inequívocos, preservando zeros à esquerda."""
    loja = str(loja or '').strip()
    tipo = str(tipo or '').strip()
    sequencia_oxxo = str(sequencia_oxxo or '').strip()
    queryset = queryset if queryset is not None else Inventario.objects.all()
    candidatos = queryset.filter(
        base__empresa_id=empresa_id,
        cliente__sigla=cliente_sigla,
        loja=loja,
        data_inicio=data_operacional,
        tipo=tipo,
    ).select_related('base', 'cliente')

    ids = tuple(candidatos.order_by('pk').values_list('pk', flat=True))
    if not ids:
        return ResultadoVinculo(ResultadoVinculo.Status.SEM_AGENDA)

    if len(ids) == 1:
        candidato = candidatos.get(pk=ids[0])
        identidade = getattr(candidato, 'identidade_monitoramento', None)
        referencia_independente = bool(
            identidade is not None
            and identidade.confirmada
            and identidade.sequencia_oxxo
        )
        sequencia_consistente = None
        if sequencia_oxxo and referencia_independente:
            sequencia_consistente = identidade.sequencia_oxxo == sequencia_oxxo
        return ResultadoVinculo(
            ResultadoVinculo.Status.VINCULO_UNICO,
            candidato,
            ids,
            sequencia_consistente=sequencia_consistente,
            referencia_independente=referencia_independente,
        )
    return ResultadoVinculo(ResultadoVinculo.Status.AMBIGUO, candidatos=ids)
