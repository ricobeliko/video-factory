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

## 2. Rotas Diretas do Canal `Dose Diária De Internet` (`UCss-ng7mkGuB2v-5KKtIN9A`)
- **Painel:** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A`
- **Analytics — Visão geral (28d):** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/analytics/tab-overview/period-default`
- **Analytics — Conteúdo (Todos / Vídeos / Shorts):** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/analytics/tab-reach_viewers/period-default`
- **Lista de Shorts:** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/videos/short`
- **Lista de Vídeos Longos:** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/videos/upload`
- **Comentários do canal:** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/comments/inbox`
- **Posts / Comunidade:** `https://studio.youtube.com/channel/UCss-ng7mkGuB2v-5KKtIN9A/videos/posts`
- **Detalhes de um Short/Vídeo:** `https://studio.youtube.com/video/<VIDEO_ID>/edit`
- **Comentários de um Short/Vídeo:** `https://studio.youtube.com/video/<VIDEO_ID>/comments`

## 3. Leitura Obrigatória Antes de Operar
Consulte sempre `references/learned-playbooks.md` para evitar armadilhas já mapeadas em campo (filtro oculto de comentários, bloqueio de `setInputFiles` em páginas com contexto de autenticação Google, limitação de Teste A/B em Shorts e estabilidade do Modo Avançado).
