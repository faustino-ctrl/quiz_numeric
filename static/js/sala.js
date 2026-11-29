const socket = io();
const codigo = JSON.parse(document.body.dataset.codigo);
const token = JSON.parse(document.body.dataset.token);

let turnoAtual;
let cronometro;
let timerErro;
let timerSaida;

function elemento(id) {
    return document.getElementById(id);
}

function mostrar(id, visivel, display = "block") {
    elemento(id).style.display = visivel ? display : "none";
}

function adicionar(lista, tag, texto, classe = "") {
    const item = document.createElement(tag);
    item.textContent = texto;
    item.className = classe;
    lista.appendChild(item);
    return item;
}

function desenharBarra(dados) {
    clearInterval(cronometro);
    turnoAtual = dados?.turno_id;

    const barra = elemento("barra-tempo");
    barra.style.transition = "none";
    barra.style.width = "100%";
    barra.classList.remove("acabando");
    if (!turnoAtual) return;

    const duracao = dados.tempo_por_turno * 1000;
    const prazo = performance.now() + dados.tempo_restante_ms;
    function atualizar() {
        const restante = Math.max(0, prazo - performance.now());
        barra.style.width = (100 * restante / duracao) + "%";
        barra.classList.toggle("acabando", restante <= 3000);
        if (restante === 0) clearInterval(cronometro);
    }

    cronometro = setInterval(atualizar, 100);
    atualizar();
}

function mostrarEspera(dados, souCriador) {
    const jogadores = elemento("lista-jogadoras");
    jogadores.replaceChildren();
    for (const jogador of dados.jogadores) adicionar(jogadores, "li", jogador.nome);

    const movimentacao = elemento("chat-sala");
    movimentacao.replaceChildren();
    for (const mensagem of dados.mensagens) adicionar(movimentacao, "p", mensagem);
    movimentacao.scrollTop = movimentacao.scrollHeight;

    mostrar("botao-iniciar", souCriador && dados.jogadores.length >= 2 && !dados.mostrar_ranking_final, "inline-block");
    mostrar("ranking-final", dados.mostrar_ranking_final);
    mostrar("botao-voltar-espera", souCriador, "inline-block");

    const ranking = elemento("lista-ranking");
    ranking.replaceChildren();
    for (const jogador of dados.ranking) {
        adicionar(ranking, "li", jogador.nome + " - " + jogador.pontos + " pts");
    }
}

function mostrarPartida(dados) {
    const rodada = dados.fase === "desempate"
        ? "Prorrogação · Rodada " + (dados.rodada_atual - dados.total_rodadas)
        : "Rodada " + dados.rodada_atual + " de " + dados.total_rodadas;
    elemento("texto-rodada").textContent = rodada + " · Tentativa "
        + dados.tentativa_atual + " de " + dados.tentativas_por_pergunta;

    const minhaVez = token === dados.turno_token;
    const textoTurno = elemento("texto-turno");
    if (minhaVez) textoTurno.textContent = "Sua vez";
    else if (dados.turno_nome) textoTurno.textContent = "Vez de: " + dados.turno_nome;
    else textoTurno.textContent = "Rodada encerrada";

    const placar = elemento("lista-pontuacao");
    placar.replaceChildren();
    for (const jogador of dados.jogadores) {
        const item = adicionar(placar, "li", "", "item-placar");
        if (jogador.token === dados.turno_token) {
            item.classList.add("ativo");
            item.setAttribute("aria-current", "true");
        }
        adicionar(item, "span", jogador.nome, "placar-nome");
        adicionar(item, "span", jogador.pontos + " pts", "placar-pontos");
    }

    const historico = elemento("historico-respostas");
    historico.replaceChildren();
    for (const resposta of dados.historico_respostas) {
        if (resposta.resposta == null) {
            adicionar(historico, "p", resposta.nome + " — " + resposta.frase, "resposta-sem-resposta");
        } else {
            const pontos = resposta.pontos_recebidos ? " · +" + resposta.pontos_recebidos + " pts" : "";
            const texto = resposta.nome + " respondeu " + resposta.resposta + pontos + " · " + resposta.frase;
            adicionar(historico, "p", texto, resposta.acertou ? "resposta-certa" : "resposta-errada");
        }
    }
    historico.scrollTop = historico.scrollHeight;
}

socket.on("connect", function () {
    socket.emit("entrar_socket_sala", { codigo, token }, function (aceito) {
        if (!aceito) window.location.reload();
    });
});

socket.on("disconnect", function () {
    desenharBarra();
    elemento("campo-resposta").disabled = true;
    elemento("botao-responder").disabled = true;
});

socket.on("estado_sala", function (dados) {
    elemento("criador-sala").textContent = dados.criador_nome;
    elemento("aviso-rodada").textContent = dados.aviso_rodada;
    mostrar("aviso-rodada", dados.aviso_rodada);
    mostrar("tela-espera", !dados.em_jogo);
    mostrar("tela-jogo", dados.em_jogo);
    elemento("texto-pergunta").textContent = dados.em_jogo ? dados.pergunta_atual : "Aguardando início da partida";

    const campo = elemento("campo-resposta");
    const minhaVez = dados.em_jogo && token === dados.turno_token;
    campo.disabled = !minhaVez;
    elemento("botao-responder").disabled = !minhaVez;
    if (minhaVez && turnoAtual !== dados.turno_id) campo.focus();
    if (!minhaVez) campo.value = "";
    desenharBarra(dados);

    if (dados.em_jogo) {
        mostrar("ranking-final", false);
        mostrarPartida(dados);
    } else {
        elemento("texto-rodada").textContent = "";
        mostrarEspera(dados, token === dados.criador_token);
    }
});

socket.on("erro_jogo", function ({ mensagem }) {
    clearTimeout(timerErro);
    elemento("mensagem-erro").textContent = mensagem;
    mostrar("mensagem-erro", true);
    timerErro = setTimeout(() => mostrar("mensagem-erro", false), 2500);
});

socket.on("aviso_saida", function ({ mensagem }) {
    clearTimeout(timerSaida);
    const aviso = elemento("aviso-saida");
    aviso.textContent = mensagem;
    aviso.hidden = false;
    timerSaida = setTimeout(() => { aviso.hidden = true; }, 5000);
});

elemento("botao-responder").onclick = function () {
    const campo = elemento("campo-resposta");
    socket.emit("enviar_resposta", { resposta: campo.value.trim(), turno_id: turnoAtual });
    campo.value = "";
};

elemento("campo-resposta").onkeydown = function (evento) {
    if (evento.key === "Enter") elemento("botao-responder").click();
};

elemento("botao-iniciar").onclick = () => socket.emit("iniciar_partida");
elemento("botao-voltar-espera").onclick = () => socket.emit("voltar_para_espera");

elemento("botao-sair").onclick = function () {
    if (!confirm("Deseja realmente sair da sala?")) return;
    elemento("botao-sair").disabled = true;
    socket.timeout(1500).emit("sair_da_sala", () => { window.location.href = "/lobby"; });
};

elemento("botao-menu").onclick = function () {
    const menu = elemento("dropdown-menu");
    mostrar("dropdown-menu", menu.style.display === "none");
};
