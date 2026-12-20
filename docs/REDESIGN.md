# Redesign do painel — auditoria e plano

Branch: `redesign-ui`. Registro vivo: o que foi achado, o que muda e por quê.

## 1. Baseline (antes de mexer)

| Checagem | Resultado |
|---|---|
| `ruff check` / `ruff format --check` | passa (53 arquivos) |
| `mypy app` | passa (33 arquivos) |
| `pytest --cov=app --cov-fail-under=80` | 79 passed, cobertura 87,2 % |

Regra: nenhuma mudança pode piorar isso. `.coverage` é rastreado no upstream: nunca incluir em commit.

## 2. Mapa do que existe hoje

Painel de 4 abas (Dashboard, Presets, Histórico, Integrações & API), `index.html` de 674 linhas,
JS em módulos (`sessions.js` 786 linhas, `presets.js`, `api.js`, `terminal.js`, `integrations.js`,
`state.js`, `main.js`), Tailwind pela CDN, `xterm.js`, SSE para atualização ao vivo.

## 3. Problemas encontrados

### Informação repetida ou de pouco valor
- **Saldo e taxa/hora aparecem duas vezes** (cabeçalho e cartões de KPI).
- **"Sessões ativas: 1" aparece no cartão e no selo da aba**, e pode contradizer a lista (visto com a lista vazia).
- **"Gasto no histórico"** é um cartão inteiro para um número que mora na aba Histórico.
- **Hora "Sync 12:16:40 AM"** em formato AM/PM, num painel em português, sem dizer o que sincronizou.
- **Selo de versão (`v0.3.1`) no cabeçalho** e uma **pílula vazia** sem função visível ao lado do saldo.
- Duas pílulas de estado ("Ao vivo" e "Colab: OK") com o mesmo peso visual de elementos clicáveis.

### Fluxo e hierarquia
- **Iniciar é um botão pequeno no canto direito** de um cartão cheio de etiquetas (slug, `:11434→11434`, `idle 10m`, `max 180m`). O dado técnico pesa mais que a ação.
- O cartão de um preset **continua oferecendo "Iniciar" mesmo com a sessão dele rodando**.
- **Cartão de sessão**: status, nome, GPU, URL, stepper de 5 etapas (todo verde depois de pronto), 3 linhas de números, 4 controles de estilos diferentes (roxo, borda verde, vermelho, select) e **log bruto sempre aberto**.
- Os controles de risco (**Encerrar**) e os de rotina (Terminal) usam cores sem lógica comum.
- **Para usar a API (o que o usuário quer), é preciso copiar a URL de um chip pequeno**; não há ação "copiar".

### Navegação
- **No celular as abas somem**: não há como chegar em Presets, Histórico ou Integrações (confirmado a 390 px).
- No desktop, com o selo numérico em "Dashboard", a aba "Integrações" **é cortada** ("Integra").
- Em tela estreita, "Sincronizar" **sobrepõe** a pílula de estado.
- "Sincronizar" é um botão manual num painel que já atualiza ao vivo: ruído.

### Formulários
- **Modal "Novo Preset" com 12 campos soltos**, sem agrupamento, com jargão (`ready timeout`, `keep-alive ping`, `runtime máximo (0=off)`).
- Slug exposto como campo principal; nome da sessão repetindo valores.

### Aba Integrações & API
- **3 blocos grandes de código + tabela de 23 endpoints**. É referência para quem integra, não painel de uso diário.
- Textos longos e explicativos em quase todo bloco.

### Texto e visual
- Etiquetas em monoespaçado por toda parte e rótulos em caixa-alta espaçada: cara de "painel técnico gerado".
- Cores de destaque diferentes para cada KPI (verde, âmbar, azul, roxo) sem significado.
- Sem movimento com função: o estado "iniciando" não é visível como progresso.

## 4. Decisões propostas (a aprovar)

### Fica
Todas as funções: iniciar/parar, terminal web, ajuste de auto-stop, keep-alive, presets (CRUD + YAML),
histórico com filtros e CSV, referência da API, login por chave e Google, estado do Colab.
**Nenhum endpoint da API é removido** (clientes externos dependem deles).

### Sai (da tela)
1. Cartões de KPI duplicados: saldo e taxa só uma vez.
2. Cartão "Gasto no histórico" do Dashboard (vai para o topo da aba Histórico).
3. Selo "Sessões ativas" duplicado.
4. Botão "Sincronizar" (o painel é ao vivo; fica um indicador discreto).
5. Pílula vazia e selo de versão no cabeçalho (versão vai para o rodapé/Sobre).
6. Etiquetas técnicas dos cartões (slug, portas) — passam a aparecer só em "Detalhes".
7. Textos explicativos longos nas telas.

### Muda
1. **Cabeçalho único e fino**: marca à esquerda; navegação em controle segmentado; à direita, saldo + estado do Colab.
2. **Dashboard = uma pergunta: "o que está rodando e como eu uso?"**
   - Sessão ativa em destaque, com **uma ação principal** (copiar URL da API / abrir terminal) e as demais em um menu "⋯".
   - **Progresso de início** como linha única com a etapa atual e animação suave; some ao ficar pronto.
   - Log recolhido por padrão, aberto em "Detalhes".
   - Sem sessão: **cartões de preset grandes, com um botão "Iniciar" claro**, mostrando só GPU, modelo e custo estimado por hora.
3. **Custo antes de iniciar**: mostrar "≈ X units/hora" e quanto dura o saldo.
4. **Navegação no celular**: barra inferior com 4 ícones.
5. **Modal de preset em seções recolhíveis**: Básico (nome, GPU, modelo) e Avançado (portas, tempos, script).
6. **Aba Integrações**: um snippet por vez (abas Python / curl / variáveis) e tabela de endpoints recolhida.
7. **Uma cor de destaque** e cores de estado só para estado (ok, aviso, erro).
8. **Movimento com função**: transição entre abas, entrada/saída de cartões, progresso de início, contagem de números, respeitando `prefers-reduced-motion`.
9. Hora no formato do navegador do usuário (24 h em pt-BR).

### Backend (só acréscimos)
- `/api/overview` ganha o custo estimado por preset e a previsão de duração do saldo (campos novos, nada removido).
- Mensagens de erro de início em linguagem direta (o que falhou e o que fazer).

## 5. Referências de estilo
Maestri, Termius, Prism e Apple: superfícies limpas, tipografia do sistema, muito espaço, uma ação
principal por tela, vidro/blur só onde há sobreposição, curvas de animação suaves e curtas (150–250 ms).

## 6. Validação (como vou provar)
1. `ruff`, `mypy`, `pytest` com cobertura ≥ 80 % em cada etapa.
2. Servidor de testes com cliente Colab falso (sem credenciais), capturas em 1440, 1024 e 390 px.
3. Fluxos no navegador: iniciar, acompanhar etapas, copiar URL, terminal, parar, criar/editar/excluir preset, filtrar histórico, exportar CSV, login.
4. Conferir `prefers-reduced-motion` e navegação por teclado.
5. Lista de funções antes/depois: nada some sem estar aqui.

## 7. Registro de mudanças

### Backend (commit `feat(api)`, só acréscimos)
- `GET /api/presets` ganha `rate_estimates` (média de units/h por GPU a partir do histórico).
- Payload de sessão ganha `error_hint` (dica curta em português, derivada da mensagem de erro).
- Testes novos em `tests/unit/test_redesign_backend.py`. Nenhum endpoint removido ou alterado.

### Frontend
- **Estilo próprio** (`styles.css`, tokens em variáveis CSS) no lugar do Tailwind CDN: sem dependência externa para o visual, sem flash de conteúdo sem estilo e funciona offline. `xterm.js` continua pela CDN.
- **Cabeçalho único**: marca, navegação segmentada com indicador deslizante, saldo + consumo, estado do Colab (ponto) e conexão ao vivo (ponto). Saíram: selo de versão (foi para o rodapé), pílula vazia, botão Sincronizar, KPIs duplicados.
- **Mobile**: barra inferior com 4 ícones (antes não havia navegação).
- **Início**: cartão de sessão com endereço + Copiar, métricas, progresso de início e ações principais; ajustes e log recolhidos; estado vazio; presets com custo estimado e "Em execução" quando já ligados.
- **Confirmações** em diálogo próprio (antes `window.confirm`), com Esc para cancelar.
- **Formulário de ambiente** em Básico + Avançado, com identificador automático.
- **Histórico** com resumo, motivos legíveis e hora em 24 h.
- **API** com um snippet por vez e referência recolhida.
- **Movimento** curto e com função (entrada de telas e cartões, progresso, troca de aba, número do saldo, toasts), desligado com `prefers-reduced-motion`.

### Validação (feita em servidor de teste com cliente Colab falso)
- `ruff`, `mypy`, `pytest` (cobertura ≥ 80 %) passando.
- 28 verificações no navegador (Playwright): iniciar/parar com confirmação, copiar endereço, keep-alive, auto-stop, terminal abre/fecha, criar/editar/excluir ambiente, YAML inválido mostra erro, filtro e CSV do histórico, abas de código, teclado, `prefers-reduced-motion`, estado de erro com dica e "Tentar novamente".
- Sem rolagem horizontal de 320 a 1920 px nas 4 abas.
- Não testado: login Google OAuth e SSH real no terminal (dependem de credenciais e de uma VM de verdade).

### Rodada 2: mais fluidez, animações leves
- **Só `transform` e `opacity`** nas animações (auditado nos `@keyframes`), para rodar na GPU sem relayout.
- Brilho que segue o cursor nos cartões de ambiente (só variáveis CSS, atualizadas por `requestAnimationFrame` enquanto o mouse está sobre o cartão).
- Anel verde suave quando uma sessão fica pronta; ponto de "Em execução" com pulso em `transform`.
- Blocos do cartão (endereço, métricas, progresso, erro) entram com deslize curto e escalonado.
- Cartões saem com fade em vez de sumir de uma vez; esqueletos de carregamento antes do primeiro dado.
- Troca de aba com direção (esquerda/direita conforme a ordem); indicador deslizante também na barra do celular.
- Cabeçalho ganha contorno ao rolar; fundo com brilho estático e discreto (sem animação).
- Botão copiar vira "✓ Copiado"; switch com mola curta.
- Barra de progresso: brilho passou de `background-position` para `transform`.
- Tudo desligado com `prefers-reduced-motion`.
- **Medição** (Chromium headless): 2 ms de CPU a cada 5 s em repouso e 14 ms com sessão rodando; 29/29 verificações de fluxo; sem rolagem horizontal de 320 a 1920 px.

