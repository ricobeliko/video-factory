---
name: operacao-studio-youtube
description: Use esta skill sempre que um agente precisar abrir o YouTube Studio (`studio.youtube.com`) via subagente `browser` para auditar Analytics, responder/fixar comentários, agendar Enquetes/Quizzes na aba Comunidade ou vincular Vídeos Relacionados. Contém regras de estabilidade (1 aba), segurança (zero login automático) e limitações conhecidas do Studio.
---

# Skill: Operação Segura no YouTube Studio

## 1. Regras Inegociáveis de Segurança
1. **Nunca automatize login do Google (`accounts.google.com`):** delegue `https://studio.youtube.com` ao subagente `browser` (`Model: "flash"`). Se cair em login, pare e peça ao usuário para logar manualmente na aba, depois retome com `send_message` no mesmo `conversationId`.
2. **1 única aba sempre:** feche abas excedentes se existirem. O YouTube Studio é uma SPA pesada; acumular abas causa `OP_TIMEOUT`. Entre tarefas pesadas ou trocas de canal, faça flush rápido em `about:blank`.
3. **Sem ação destrutiva:** nunca exclua vídeos, nunca mude visibilidade para privado/excluído e nunca publique enquetes em lote sem confirmação do operador.
4. **Zero leitura de secrets:** nunca imprima cookies, tokens ou credenciais.

## 2. Rotas Diretas dos 2 Canais Gerenciados (Ambas as contas Google salvas via "Mudar de conta")

> **Isolamento:** operar SOMENTE nos 2 canais abaixo. **NUNCA** mexer em `Dose Diária de Histórias e mistérios` ou `Daily Survival Mysteries`.

### Canal 1 — `Dose Diária De Internet` (`UCss-ng7mkGuB2v-5KKtIN9A`, profile `default`)
- **Painel:** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A`
- **Analytics — Visão geral (28d):** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/analytics/tab-overview/period-default`
- **Analytics — Conteúdo (Todos / Vídeos / Shorts):** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/analytics/tab-reach_viewers/period-default`
- **Lista de Shorts:** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/videos/short`
- **Comentários do canal:** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/comments/inbox`
- **Posts / Comunidade:** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/videos/posts`
- **Ganhos / YPP:** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/monetization`

### Canal 2 — `Dose Diária de Escolhas` (`UC-6HoUNwajH-tLkK_rlNp9Q`, profile `profile-4d18bf9a5d94`)
- **Painel:** `https://studio.youtube.com/channel/UC-6HoUNwajH-tLkK_rlNp9Q`
- **Analytics — Visão geral (28d):** `https://studio.youtube.com/channel/UC-6HoUNwajH-tLkK_rlNp9Q/analytics/tab-overview/period-default`
- **Analytics — Conteúdo / Público:** `https://studio.youtube.com/channel/UC-6HoUNwajH-tLkK_rlNp9Q/analytics/tab-reach_viewers/period-default`
- **Lista de Shorts:** `https://studio.youtube.com/channel/UC-6HoUNwajH-tLkK_rlNp9Q/videos/short`
- **Comentários do canal:** `https://studio.youtube.com/channel/UC-6HoUNwajH-tLkK_rlNp9Q/comments/inbox`
- **Posts / Comunidade:** `https://studio.youtube.com/channel/UC-6HoUNwajH-tLkK_rlNp9Q/videos/posts`
- **Ganhos / YPP:** `https://studio.youtube.com/channel/UC-6HoUNwajH-tLkK_rlNp9Q/monetization`

### Rotas por Vídeo (qualquer um dos 2 canais)
- **Detalhes de um Short/Vídeo:** `https://studio.youtube.com/video/<VIDEO_ID>/edit`
- **Comentários de um Short/Vídeo:** `https://studio.youtube.com/video/<VIDEO_ID>/comments`
- **Troca entre as 2 contas salvas:** clique no avatar (canto superior direito) → **`Mudar de conta`** → selecione o canal desejado (sem nunca tentar login em `accounts.google.com`).

## 3. Leitura Obrigatória Antes de Operar
Consulte sempre `references/learned-playbooks.md` para evitar armadilhas já mapeadas em campo (filtro oculto de comentários, bloqueio de `setInputFiles` em páginas com contexto de autenticação Google, limitação de Teste A/B em Shorts e estabilidade do Modo Avançado).
