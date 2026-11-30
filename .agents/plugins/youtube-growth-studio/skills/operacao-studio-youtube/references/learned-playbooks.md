# Playbooks Aprendidos em Campo — YouTube Studio (Video Factory)

> Memória operacional evolutiva consolidada a partir das validações reais em `fabrica-animacao` e da auditoria de campo de `2026-11-30` no canal **Dose Diária De Internet** (`UCss-ng7mkGuB2v-5KKtIN9A`).

---

## 1. Shorts 9:16 vs. Vídeos Longos 16:9 (Teste A/B e Capas)
- **Shorts 9:16:** o YouTube Studio Desktop **NÃO** oferece Teste A/B de 3 capas nem upload de `.png` customizado. O ganho de clique/retenção vem do **Frame-Capa embutido (0,0s–1,5s)** + **Gancho imediato** + **Título curto sem clichê** + **Duração 32–48s**.
- **Vídeos Longos 16:9 (expansão futura):** o Studio Desktop oferece **`Teste A/B`** (`Título e miniatura`, 3 variantes) automatizável fora do sandbox do navegador via Playwright + Edge com perfil dedicado (referência: `c:\Projetos\fabrica-animacao\engine\pipeline\publish\studio-ab-thumbs.ts`).

## 2. Bloqueio de Upload (`setInputFiles`) no Navegador Integrado do Antigravity
- O sandbox do navegador integrado do Antigravity bloqueia `setInputFiles` em `studio.youtube.com` por ser página com contexto de autenticação protegido (`accounts.google.com`). **Nunca tentar contornar!**
- **O que funciona 100% automaticamente no navegador integrado:**
  - Auditoria completa de Analytics, Shorts, Vídeos, Comentários e Comunidade;
  - Postar, responder e **fixar comentários no topo**;
  - Criar/agendar **Enquetes de texto e Quizzes** na aba Posts (Comunidade);
  - Editar metadados textuais (Título, Descrição, Tags, Playlist, `Uso de IA: Sim`) e vincular `Vídeo relacionado` em Shorts.
- **Upload de arquivos binários (`.mp4`):** continuar usando o pipeline oficial da Video Factory via **Post for Me API v1** (`app/services/post_for_me.py`).

## 3. Filtro Oculto na Aba Comentários (`/video/<ID>/comments`)
- Ao abrir `/video/<ID>/comments`, o Studio aplica por padrão o filtro **`Status de resposta: Sem resposta`**, ocultando comentários do próprio canal ou já respondidos.
- **Solução obrigatória:** remover o chip `Status de resposta` antes de verificar ou fixar. Passar o mouse sobre o comentário → `⋮` → **`Fixar no topo`** (confirmar selo `Fixado`).

## 4. Métricas de Shorts na Interface PT-BR do Studio (`2026-11-30`)
- Em **Analytics → Conteúdo → Shorts**, o Studio exibe:
  - **Visualizações** (reproduções iniciadas) e **Visualizações intencionais** (visualizações engajadas);
  - **Engajamento dos espectadores:** `% Continuaram assistindo` (*Viewed / Stayed to watch*) vs. `% Ignorado` (*Swiped away*) — esta é a métrica equivalente ao CTR para Shorts.
- O **Modo Avançado** traz `Impressões de miniaturas` e `Taxa de cliques na miniatura (CTR %)` consolidados por vídeo (impressões fora do feed de Shorts, como Pesquisa e Páginas do canal).
- **Atenção de estabilidade:** tentar abrir o seletor pesado de "Métricas" para adicionar várias colunas extras de uma vez no Modo Avançado pode dar timeout no renderizador da aba; coletar primeiro a tabela padrão e usar flush `about:blank` se a página ficar lenta.

## 5. Limite de 1 Única Aba e Flush Entre Telas
- Sempre fechar abas excedentes do Studio no início da execução e navegar na mesma aba. Acumular abas do `studio.youtube.com` causa `OP_TIMEOUT`.

## 6. Vídeos Programados / Privados em `Vídeo relacionado` e Telas Finais
- Vídeos `Privados`, `Não listados` ou `Programados` não aparecem na busca de **`Vídeo relacionado`** de um Short nem em **`Tela final → Vídeo específico`**. Essas ligações só podem ser feitas após o vídeo alvo virar **Público**.
