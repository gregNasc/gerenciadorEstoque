# Contrato da API de Monitoramento v1

Todas as rotas exigem HTTPS, `Content-Type: application/json` e a credencial
individual no cabeçalho `Authorization: Bearer <token>`. O token nunca integra a
URL, o corpo ou os logs. O servidor deriva empresa, patrimônio e base da
credencial e do cadastro atual do equipamento.

## Identificação e heartbeat

`POST /monitoramento/api/v1/identificacao/`

```json
{"versao_esquema":1,"numero_serie":"SN-FICTICIO-01","versao_agente":"M.9"}
```

Retorna S/N, patrimônio, modelo quando disponível, nome e ID oficial da base
cadastrada e `confirmado_em`. O heartbeat usa o mesmo corpo em
`POST /monitoramento/api/v1/heartbeat/` e não cria leitura. Os campos adicionais
da M.10 são compatíveis com agentes anteriores.

## Leitura ou evento

`POST /monitoramento/api/v1/leituras/`

```json
{
  "evento":"11111111-1111-4111-8111-111111111111",
  "versao_esquema":1,
  "numero_serie":"SN-FICTICIO-01",
  "tipo":"EVENTO",
  "observado_em":"2026-12-18T23:58:00-03:00",
  "ordem_origem":42,
  "loja":"0001234",
  "data_operacional":"2026-12-18",
  "ciclo":1,
  "sequencia_oxxo":"0000456",
  "dados":{"Status Collect":"ABERTO","Progresso estimado":"50%"},
  "mudancas":["Progresso estimado → 50%"]
}
```

O mesmo UUID, instalação e conteúdo devolve a confirmação original. Alterar o
conteúdo do UUID ou reutilizar a ordem de origem gera `409`. Agenda ausente ou
duplicada é persistida e confirmada com `202`; o servidor pode reprocessá-la
sem reenvio. A sequência OXXO nunca desempata agendas duplicadas.

Erros permanentes de contrato usam `400`, versão incompatível usa `422`,
credencial inválida usa `401/403`, colisão usa `409` e limite usa `429` com
`Retry-After`.

Quando a agenda é inequívoca, a confirmação da leitura acrescenta
`base_inventario_id`, `base_inventario`, `loja` e `data_operacional`. O agente
compara IDs, nunca nomes. Bases distintas na mesma empresa produzem lembrete
informativo e o evento continua aplicado; empresa divergente permanece
bloqueada pela credencial.

## Metadados de carga dos coletores — M.10.1

Agentes M.10.1 podem enviar os campos opcionais `Carga · ...` dentro de
`dados`. Eles contêm somente contagens, estados, horários e motivos resumidos.
Produtos, conteúdo, caminhos locais, hashes e credenciais não integram o
contrato. A ausência desses campos em agentes anteriores significa “Não
monitorado” e não invalida o evento.
