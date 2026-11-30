---
name: embalagem-shorts-ypp
description: Use esta skill ANTES de definir pautas, escrever roteiros, ajustar o topic_brief ou gerar frames-capa para YouTube Shorts na Video Factory. Garante Shorts curtos (32-48s), embalagem baseada em outliers reais BR (meta Viewed >= 65-70% e Retenção >= 90-105%) e 100% de conformidade com a monetização do YouTube (YPP).
---

# Skill: Embalagem-Primeiro para Shorts Curtos & Monetização YPP

## Regra Central
**Nenhum Short entra em produção antes de passar pela tríade Embalagem + Duração Curta + Filtro YPP.**
Em Shorts, 94%+ do tráfego vem do Feed: se o espectador desliza nos primeiros **1,5 segundos** (baseline atual: **68,4% ignorado / 31,6% ficaram**), o algoritmo trava o vídeo em ~1.000 views. E se o vídeo tem **60–90s** sem ritmo extremo, a retenção cai para **58–64%** e o vídeo morre antes de escalar.

---

## 1. Contrato de Duração & Ritmo (Shorts Mais Curtos)
- **Duração-alvo estrita:** **32 a 48 segundos** (teto duro: **52 segundos**; piso mínimo: **15 segundos**).
- **Volume de texto falado (pt-BR):** **85 a 125 palavras** no máximo (velocidade natural enérgica ~2,5–2,8 palavras/s).
- **Estrutura de 4 blocos:**
  1. **`0,0s – 1,5s` (Gancho + Frame-Capa):** frase de impacto imediato + texto gigante de 2–4 palavras na tela. **Zero** saudação, **zero** introdução morna.
  2. **`1,5s – 12s` (Contexto Visual / Escala):** mostra o fato/objeto/comparação de forma concreta (números reais, escala impossível, bastidor).
  3. **`12s – 34s` (Revelação + Virada):** explicação real e surpreendente em frases curtas, com mudança visual a cada **2 a 4 segundos**.
  4. **`34s – 46s` (Fecho Loop ou Pergunta-Isca):** encerra com um corte limpo que reconecta ao gancho inicial (elevando retenção > 100%) OU com uma pergunta curta polarizadora que dispara comentários.

---

## 2. Regras de Título (Baseadas nos 10 Outliers BR Validados)
- **Comprimento ideal:** **25 a 55 caracteres** (legível inteiro no celular sem cortar a palavra forte).
- **Fórmulas comprovadas nos 10 outliers BR + vencedores do canal:**
  - **Segredo / Bastidor:** *"O QUARTO SECRETO dos aviões que passageiros NUNCA veem!"* (`2 mi`)
  - **Número / Escala Concreta:** *"Como um avião de 200 TONELADAS consegue voar?"* (`1,3 mi`)
  - **Proibição / Alerta:** *"NUNCA acorde um sonâmbulo assim!"* / *"NUNCA retire isso do lugar..."* (`835 mil`)
  - **Desafio Interativo:** *"Você vai sentir DOIS narizes... testa aí"* (`369 mil`)
  - **"E se..." de Escala Impossível:** *"E se você cortasse uma árvore do tamanho da Terra?"* (`1,6 mi`)
  - **Duelo Direto:** *"Cobra ou Abelha Africana: qual é mais letal?"* (`1.730` — top do canal)
  - **Ultracurto (2–6 palavras):** *"O cérebro criou o próprio nome"* (`236 mil`) / *"Ricochete letal?"* (`652 mil`)
- **Clichês PROIBIDOS (lista de bloqueio do canal):**
  - ❌ `"A verdade revelada!"`
  - ❌ `"A verdade vai te chocar!"`
  - ❌ `"A verdade que ninguém te conta!"`
  - ❌ `"Você não vai acreditar..."`
  - ❌ Numeração de episódio (`Ep. 2`, `Parte 3`) em título de Short avulso.
- **Emojis:** no máximo **1 a 2 emojis** relevantes (ou zero); hashtags (3–5) vão no final da **descrição**, nunca poluindo o título (ou no máximo `#shorts` se necessário).

---

## 3. Regra do Frame-Capa (0,0s–1,5s) para Shorts
Como o YouTube Studio Desktop **não** suporta upload de thumbnail `.png` nem Teste A/B de 3 capas em Shorts 9:16:
1. Embutir uma manchete de **2 a 4 palavras gigantes** nos primeiros **1,5s** (ex.: `QUARTO SECRETO`, `200 TONELADAS`, `DOIS NARIZES`, `SEM OXIGÊNIO`).
2. Alto contraste: texto amarelo `#FFE600` ou branco `#FFFFFF` com **contorno preto grosso (`6–8px`)**, posicionado na **zona segura superior/central** (longe dos botões da direita e da legenda inferior do player de Shorts).
3. O Frame-Capa **complementa** o título — nunca repete a frase inteira do título.

---

## 4. Checklist Obrigatório de Monetização YouTube (YPP)
Antes de aprovar qualquer pauta ou lote:
1. **Originalidade (Anti Reused / Inauthentic Content):**
   - O vídeo agrega narrativa própria, pesquisa factual real e edição visual original? (❌ Proibido reciclar `#edit`/`#funny` de clipes de terceiros ou repetir o mesmo script/template palavra por palavra).
2. **Precisão Factual & Adequação a Anunciantes:**
   - A promessa do título é entregue com fato real e verificável? (❌ Proibido alarmismo médico falso, conselho perigoso ou violência gráfica que cause ícone amarelo/desmonetização).
3. **Transparência de IA:**
   - Sempre manter `contains_synthetic_media = True` (`Conteúdo alterado ou sintético: Sim`) quando usar visuais/voz gerados por IA realista.
4. **Crescimento 100% Orgânico:**
   - ❌ Nunca usar YouTube Promotions/Ads para tentar bater metas de YPP (views/horas pagas não contam para elegibilidade e derrubam retenção orgânica).
5. **Higiene Pré-Aplicação ao YPP:**
   - Os revisores do YPP analisam os vídeos **mais assistidos** e os **mais recentes** do canal. Antes de pedir monetização, auditar vídeos antigos de clipes de terceiros (ex.: edits de 2024 do canal) para decidir com o operador se devem ser removidos/privados.

---

## 5. Ciclo Semanal de Aprendizado
1. Ler `docs/growth/outliers_dose_diaria_internet.json` e `docs/growth/winners_dose_diaria_internet.json` antes de cada lote.
2. A cada **7 dias**, rodar `analytics-outliers-youtube` no Studio para conferir a evolução de:
   - `% Continuaram assistindo` (meta: subir de `31,6%` → `≥ 50%` em 2 semanas → `≥ 65%–70%` em 30–60d);
   - `% média assistida` (meta: subir de `58%–64%` → `≥ 90%–105%`);
   - `CTR consolidado` (meta: subir de `2,8%` → `≥ 6%`);
   - `Comentários por Short` (meta: sair de `~0` → `≥ 5+`).
3. Promover os padrões que superarem a média do canal em `winners_dose_diaria_internet.json` e descartar os que ficarem abaixo de 40% em `Viewed`.
