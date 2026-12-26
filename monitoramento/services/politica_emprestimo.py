"""Escopo institucional exclusivo do monitor de OXX tipo T."""

def par(origem, configuracao):
    # Somente o par explícito configurado no servidor. Nunca vindo do payload.
    if not isinstance(configuracao, dict) or set(configuracao) != {'inventory_brasil','oxxo'}:
        return None
    a,b = configuracao['inventory_brasil'], configuracao['oxxo']
    if type(a) is not int or type(b) is not int or min(a,b)<1 or a==b:
        return None
    return {a:b,b:a}.get(origem)

def resolver_autorizado(resolver, configuracao, **chave):
    origem = chave['empresa_id']
    outro = par(origem,configuracao)
    local = resolver(**chave)
    if outro is None or chave.get('cliente_sigla') != 'OXX' or chave.get('tipo') != 'T':
        return local
    status = local.Status
    if local.status == status.AMBIGUO:
        return local
    remoto = resolver(**dict(chave, empresa_id=outro))
    if remoto.status == status.SEM_AGENDA:
        return local
    if local.status == status.SEM_AGENDA and remoto.status == status.VINCULO_UNICO:
        return remoto
    # Nenhum ID de agenda externa aparece em uma pendência ambígua.
    return type(local)(status.AMBIGUO)
