# A2: teste de viabilidade de uma cota de CPU só no AMF (2026-12-23, manhã)

Branch `feat/a2-amf-quota` (de `feat/a2-second-gnb` 52a7afc). Commits: b68728d (código), b268c4a
(log de quedas do kernel), 2459243 (checagem de gNB/AMF vivos, logs na limpeza). VM com o mesmo
boot 6cb487c2 do piloto, 4 vCPU. **O Windows hospedeiro pode ter estado em uso leve durante as
medições** (aviso do Ryan); os canários não mostram degradação.

**Exploratório, n = 1 por condição: nada aqui é conclusão.** Os números só dizem se o teste é
viável e o que vale olhar numa campanha.

## 1. Dá para limitar só o AMF? Sim

`amf_isolation.txt`, ao vivo:
- o AMF tem contêiner e cgroup próprios (`system.slice/docker-<id>.scope`, processos
  `entrypoint.sh` e `open5gs-amfd`, 2 threads);
- AUSF, UDM, UDR, PCF, NSSF, NRF, BSF, SMF1/2 e UPF1/2 ficam cada um no seu contêiner (nenhum divide
  o do AMF; rede `open5gs` compartilhada, PID e IPC privados);
- `attackers.py amf-quota --pct 5` → `cpu.max` do AMF `5000 100000`; AUSF/UDM/UDR seguem `max`;
- `--clear` (`docker update --cpu-quota -1`) volta a `max 100000`, sem reiniciar o contêiner.
  Na Docker 29, `docker update --cpus 0` NÃO tira a cota.

Não há nada a isolar. Efeito indireto inevitável: os outros NFs só sentem a cota pelo AMF mais lento.

## 2. CPU do AMF a 0/5/10/20 reg/s

`ladder/`: `calibrate.sh` com passos 0/60/120/240 UEs por lote de 12 s, 2 geradores, gerador dereg,
janela de 60 s. A CPU vem do cgroup (`cgroup_cpu.py`), que dá o tempo exato no intervalo, e não de
amostras do `docker stats`.

| oferecido | servido (reg/s) | AMF % de uma CPU | throttling |
|---|---|---|---|
| 0  | 0     | 0,01 | 0 |
| 5  | 4,89  | 2,20 | 0 |
| 10 | 9,76  | 4,18 | 0 |
| 20 | 19,26 | 7,49 | 0 |

(c02; `ramp_c02.txt`, `cg_c02_*.txt`.) Quase linear, ~0,37 % por reg/s. A 20 reg/s, os maiores
consumidores são os geradores (2 × 58 %), o gnb2 (16 %), o MongoDB (9 %), o AMF (7,5 %), o UDM
(6 %) e o UDR (4 %).

A c01 perdeu o gnb2 no degrau de 5 reg/s: segfault ~63 s depois do início do degrau, offset 0x3faec
(`ladder/kernel_crash_c01.txt`). É a primeira queda a 5 reg/s com o gerador dereg. Refeita como c02
(decisão N).

**Cota proposta: 6 % de uma CPU por período de 100 ms** (6 ms a cada 100 ms). Fica entre o uso a
10 (4,2 %) e a 20 reg/s (7,5 %); pela reta, o AMF a atinge por volta de 16 reg/s. O período de
100 ms é o padrão do Docker e do Kubernetes e faz parte da condição (pergunta O).

## 3. Rodada com quatro condições

Ordem `i0, stormq, i0q, storm`: sem cota e com cota, cada uma com 0 e 20 reg/s (240 UEs / 12 s, 2
geradores), `spp_sackdelay` padrão. A cota vale só durante a janela da vítima: o stop dos
atacantes e o resfriamento rodam sem cota, como depois do `storm`.

### Tentativa 1 (`a2amfquota_2312/r001`): inválida, refeita

`round_r001/`.
- No `stormq` o gnb2 deu segfault (10:16:29,125Z, offset 0x3faec).
- 0,42 s depois, o **AMF com cota abortou**: asserção do Open5GS 2.7.5
  `ran_ue_find_by_id(amf_ue->ran_ue_id)` em `npcf-build.c:41`, saída 134. Isso aconteceu enquanto
  ele removia os UEs do gnb2 com transações UDM/PCF em andamento. O log está transcrito em
  `amf_abort_transcribed.txt`, porque o `down` apagou o contêiner antes da coleta.
- Motivo gravado: `amf_quota_show_failed:stormq`, enganoso. Corrigido depois em 2459243: agora a
  rodada sai `gnb_crashed:gnb2;amf_down`, e a limpeza guarda os logs.
- Antes da queda, ciclos 1–4 da vítima no `stormq`: reg 607–871 ms, pdu 305–400 ms. No `i0`: reg
  18–28 ms, pdu ~214 ms. Isso é um bloco parcial e só vale como sensibilidade (decisão N).
- Hipótese, não verificada: a cota deixa mais transações em voo no AMF, e a liberação em massa dos
  UEs de um gNB que cai pega uma delas no meio. Uma queda do gNB sem cota nunca derrubou o AMF
  (22–23/12).

### Tentativa 2 (`a2amfquota_2312b/r001`): válida

`summary_b/`.

| bloco | AMF % (cgroup) | throttling | AMF reg/s (req / sucesso) | t_reg med (p95) | reg+pdu med | t_pdu med | ciclos > 1 s | falhas | negctl DL | VM busy |
|---|---|---|---|---|---|---|---|---|---|---|
| i0     | 0,1 | 0 %   | 0,1           | 19,0 (23,6)   | 233,5  | 214,0 | 1 | 0/8 | 9,63 | 13,8 % |
| i0q    | 0,1 | 0 %   | 0,1           | 24,0 (26,3)   | 236,0  | 213,5 | 1 | 0/8 | 9,63 | 14,0 % |
| storm  | 7,7 | 0 %   | 19,5 / 19,6   | 34,0 (51,0)   | 249,5  | 221,5 | 0 | 0/8 | 9,63 | 56,5 % |
| stormq | 6,0 | 100 % | 19,6 / 19,6   | 644,5 (791,4) | 1037,5 | 399,5 | 6 | 0/8 | 9,63 | 55,8 % |

Leitura, só indicativa (n = 1):
- A cota foi aplicada e medida certo: `cpu.max` 6000/100000 nos dois blocos com cota, `max` nos
  outros. No `stormq` o AMF ficou no teto (6,0 %), com throttling em 100 % dos períodos ativos.
- Com a cota e sem carga (`i0q`), a vítima quase não muda: reg+pdu 236 contra 233,5 ms.
- Com a cota e a tempestade (`stormq`), a vítima piora muito: t_reg ~645 ms (34 sem cota),
  reg+pdu ~1,04 s (250 sem cota), t_pdu ~400 ms (o stall de ~200 ms do SACK, mais a fila).
  Nenhuma falha, porque os timers NAS não estouraram.
- O AMF com cota continuou servindo os 19,6 reg/s: a cota atrasou, não cortou a vazão.
- O VM busy, o sys %, as trocas de contexto e as interrupções são os mesmos no storm e no stormq
  (56 %, 30 %, 92k/s, 45k/s). A diferença entre os dois é a cota do AMF, não a disputa de CPU da VM.
- O controle negativo (ue2_1, sessão já estabelecida) não mudou: 9,63 Mbps em todos os blocos, ping
  1,03–1,25 ms.
- O t_total p95 de ~1,9 s no i0 e no i0q vem de um ciclo lento por bloco (2,7 s), como os de seleção
  de célula de 22/12. Não é efeito da cota.

### Viabilidade

O teste é viável: a cota isola o AMF, é aplicada e removida dentro de uma rodada, e é verificada
por bloco. Para uma campanha, faltam:
- n > 1;
- decidir o período (pergunta O);
- tratar o risco novo: com cota, uma queda do gnb2 também pode derrubar o AMF. Aconteceu na única
  queda do gnb2 com a cota ligada (tentativa 1).
- a taxa de queda do gnb2 continua sendo o limitante: hoje de manhã, 2 dos 4 ambientes com
  tempestade perderam o gnb2 (1 a 5 reg/s na escada, 1 a 20 reg/s na rodada).

## 4. Cota revertida

A cota vive só no contêiner `amf`, que o `down` remove: `quota_reverted.txt` e
`quota_reverted_c.txt` mostram 0 contêineres rodando, nenhum `amf`, e nenhuma configuração de CPU
nos arquivos compose. Nenhum arquivo de configuração foi alterado; a cota nunca passou pelo compose.

## 5. Canários

| canário | ping ocioso (ms) | dl (Mbps) |
|---|---|---|
| início (`canary_dcota_inicio.txt`)              | 0,946 | 97,1 |
| antes da rodada 1 (`canary_dcota_preround.txt`) | 0,734 | 96,1 |
| depois da rodada 1 (`canary_dcota_fim.txt`)     | 1,00  | 96,2 |
| antes da rodada 2 (`canary_dcota_prec.txt`)     | 0,925 | 96,0 |
| depois da rodada 2 (`canary_dcota_fimc.txt`)     | 1,05  | 95,2 |

## 6. Bug encontrado no caminho

`a2_crash_log` passava ao `journalctl` uma data ISO com "T" e fuso, que ele recusa. Por isso todo
`kernel_crashes.txt` de prelim_round/calibrate/diag_sctp saiu vazio desde 22/12. Os veredictos de
queda não mudam, porque vêm do estado do docker. Corrigido em b268c4a. As linhas do kernel de todas
as quedas do `nr-gnb` desde 22/12 estão em `kernel_nr-gnb_since_2212.txt`.
