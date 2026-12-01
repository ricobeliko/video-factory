# Diagnóstico & Guia de Crescimento YPP — `Dose Diária de Escolhas`

**Canal:** `Dose Diária de Escolhas` (`@DoseDiáriadeEscolhas`)  
**Channel ID:** `UC-6HoUNwajH-tLkK_rlNp9Q`  
**Profile ID na Fábrica:** `profile-4d18bf9a5d94` (`format = quiz_dilemma`)  
**Auditoria Real no YouTube Studio:** `2026-12-01`

---

## 1. Retrato Real do Canal (YouTube Studio — Últimos 28 dias)

| Métrica | Valor Real Atual | Meta 30 dias | Diagnóstico |
| :--- | :---: | :---: | :--- |
| Inscritos totais | `72` (`+15` em 28d) | `250+` (YPP: `1.000`) | Base inicial limpa, zero vídeos de terceiros |
| Visualizações (28d) | `7.042` (`1.946` em 48h) | `50.000+` | Canal ativo com tração inicial de Shorts |
| **Continuaram assistindo vs. Ignorado** | **`25,8%`** / `74,2%` | **`≥ 55%–65%`** | **Gargalo #1:** 3 de cada 4 pessoas pulam nos 2 primeiros segundos |
| **% média assistida (Short recente)** | **`37,9%`** (`1:06`) | **`≥ 85%–100%`** | **Gargalo #2:** 8 dilemas em 66s é longo demais; público sai na metade |
| **CTR (Modo Avançado)** | **`0,9%`** (`3.726` impr.) | **`≥ 3,5%–5%`** | **Gargalo #3:** Títulos clonados (`O QUE VOCÊ PREFERE? Escolhas impossíveis...`) matam o clique |
| Espectadores recorrentes | `0%` (`97,6%` novos) | `≥ 10%` | Faltavam enquetes semanais e comentário-isca fixado |

---

## 2. Quem Realmente Assiste ao Canal (Insights Reais)

- **Gênero:** **`59,5% Feminino`** | `40,5% Masculino`
- **Faixa etária dominante:** **`80,2%` têm entre 25 e 44 anos** (`35–44 anos: 52,6%` | `25–34 anos: 27,6%` | `13–17 anos: 10,7%` | `45–54 anos: 9,1%` | `55+: 0%`)
- **Dispositivos:** Celular `58,9%` + **Smart TV `34,0%` (co-viewing `1,37` pessoas por tela — casal e família assistindo juntos no sofá!)**
- **Geografia:** Brasil `90,6%`, Portugal `2,6%`

> **Erro crítico corrigido no `topic_brief`:** O briefing antigo mencionava `"mulheres, atriz + bonita"` — desalinhado do público majoritariamente feminino adulto (`25–44 anos`) e familiar (`34% Smart TV`), além de trazer risco desnecessário de monetização no YPP.

---

## 3. Riscos & Blindagem YPP (YouTube Partner Program)

1. **Zero conteúdo reutilizado legado:** o canal começou em `2026-10-21` com produção própria (`~305` Shorts). Não há vídeos antigos de terceiros para privar.
2. **Risco de "Conteúdo Repetitivo" (CRÍTICO — corrigido agora):**
   - Publicar `~10` Shorts/dia com o **mesmo título genérico** (`"O QUE VOCÊ PREFERE? Escolhas impossíveis..."`) acende alerta de conteúdo em massa/repetitivo no algoritmo e na revisão do YPP.
   - **Solução aplicada na Fábrica (`short_growth_mode=True`):**
     - **Título único obrigatório ancorado no Dilema #1** (ex.: `"Casa Quitada ou Viajar o Mundo Grátis? 🤯"`), bloqueando títulos clonados.
     - **Duração enxuta de `30 a 48 segundos` (`5` dilemas dinâmicos, alvo `40s`)**, liberado pelo `QuizEngine`, `task.py` e `quiz_safety_gate.py` sem retenção em `REVIEW`.
     - **Visual 3D/vibrante de alto contraste** (saturação + contraste + nitidez reforçados, bordas chamativas e `OU` gigante para prender no feed e brilhar na Smart TV).
     - **Cadência sustentável:** reduzir de `scale` (`~10/dia`) para **`warmup` / `2–3 Shorts/dia`** com muito mais qualidade por vídeo.
3. **Ação manual pendente do dono do canal (Obrigatória antes do YPP):**
   - Ativar **Verificação em 2 etapas (2FA)** na conta Google do `Dose Diária de Escolhas` (`accounts.google.com`). Sem 2FA, o YouTube não libera a solicitação do YPP.

---

## 4. Ações Já Executadas no YouTube Studio (`2026-12-01`)

- [x] Botão **"Receber notificações"** ativado na aba `/monetization` (YPP).
- [x] **1ª Enquete na aba Posts publicada:** `ESCOLHA IMPOSSÍVEL: Qual você escolheria hoje sem pensar duas vezes? 👇` ([abrir post](https://www.youtube.com/post/Ugkx9c6JeZgi0I7QRDVhfjnGrH_VzvKdeDnk)).
- [x] **Comentário-isca postado e FIXADO** no Short mais recente `PXvkzVDgwqc` (*Ler mentes ou todo mundo ouvir os seus pensamentos? 🤯*).
- [x] **10 Outliers reais BR** coletados ao vivo no YouTube e salvos em [`outliers_dose_diaria_escolhas.json`](file:///c:/Projetos/MoneyPrinterTurbo-V1/docs/growth/outliers_dose_diaria_escolhas.json).

---

## 5. Novo `topic_brief` Calibrado para a Audiência Real

```text
Quiz rápido 'O que você prefere?' de 30 a 48 segundos (5 dilemas dinâmicos), feito para público brasileiro 25 a 44 anos (maioria feminino, 59,5%) e famílias/casais assistindo juntos no celular e na Smart TV. Temas vencedores: dinheiro e liberdade financeira, casa dos sonhos e viagens, família e casal, trabalho e tempo livre, superpoderes úteis no dia a dia. Dilemas concretos, divertidos, visuais e fáceis de debater em voz alta. Visual 3D vibrante de alto contraste (100% YPP seguro, zero apelo +18, zero títulos repetidos).
```
