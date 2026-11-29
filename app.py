import os
import random
import re
import secrets
from functools import wraps
from threading import Lock
from time import monotonic

from dotenv import load_dotenv
from mysql.connector import Error as ErroBanco
from flask import Flask, abort, redirect, render_template, request, session, url_for
from flask_socketio import SocketIO, emit, join_room, leave_room

from db import NIVEIS, TEMAS, buscar_perguntas

load_dotenv()

APP_BASE_URL = os.environ.get("APP_BASE_URL", "").strip()
SECRET_KEY = os.environ.get("SECRET_KEY")
if APP_BASE_URL.startswith("https://") and not SECRET_KEY:
    raise RuntimeError("Configure SECRET_KEY para manter as sessões na hospedagem.")

app = Flask(__name__)
app.config.update(
    SECRET_KEY=SECRET_KEY or secrets.token_hex(32),
    SESSION_COOKIE_NAME="quiz_numerico_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=APP_BASE_URL.startswith("https://"),
)

# No Gunicorn, conserva a seleção de worker da versão hospedada.
modo_socket = os.environ.get("SOCKETIO_ASYNC_MODE") or ("threading" if __name__ == "__main__" else None)
socketio = SocketIO(app, async_mode=modo_socket)

#expressão regular para as regras de apelido
APELIDO_MINIMO = 5
APELIDO_MAXIMO = 12
PADRAO_APELIDO = rf"[A-Za-z][A-Za-z0-9_]{{{APELIDO_MINIMO - 1},{APELIDO_MAXIMO - 1}}}"
REGRA_APELIDO = (
    f"Use {APELIDO_MINIMO} a {APELIDO_MAXIMO} caracteres. Comece com uma letra. "
    "Use apenas letras sem acento, números e sublinhado (_). Não use espaços."
)

# Prepara o token de segurança dos formulários e passa as regras do apelido ao HTML.
@app.context_processor
def injetar_csrf():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return {
        "csrf_token": session["csrf_token"],
        "apelido_minimo": APELIDO_MINIMO,
        "apelido_maximo": APELIDO_MAXIMO,
        "padrao_apelido": PADRAO_APELIDO,
        "regra_apelido": REGRA_APELIDO,
    }

#verifica se o apelido inteiro segue as regras de tamanho e formato.
def apelido_valido(apelido):
    return re.fullmatch(PADRAO_APELIDO, apelido) is not None

# Confere se o token enviado pelo formulário corresponde ao da sessão.
def validar_csrf():
    recebido = request.form.get("csrf_token", "")
    esperado = session.get("csrf_token", "")
    if not esperado or not secrets.compare_digest(recebido.encode(), esperado.encode()):
        abort(400, description="A página perdeu a sessão. Volte ao início e tente novamente.")

#só deixa o jogador acessar certas páginas se ele já tiver uma sessão de convidado
def exigir_jogador(func):
    @wraps(func)
    def protegido(*args, **kwargs):
        if "convidado_id" not in session:
            return redirect(url_for("index"))
        return func(*args, **kwargs)
    return protegido

#verifica se a vaga indicada pelo token pertence ao convidado da sessão atual.
def jogador_autorizado(codigo, token):
    sala = salas.get(codigo)
    jogador = sala["jogadores"].get(token) if sala else None
    return bool(jogador and jogador["identidade"] == session.get("convidado_id"))


salas = {} #guarda as salas pelo código
jogadores_por_socket = {} #liga cada conexão à sala e à vaga do jogador
reconexoes_pendentes = {} #registra desconexões no prazo de reconexão
# Usa uma trava compatível com o modelo de concorrência do worker.
if socketio.async_mode == "eventlet":
    from eventlet.semaphore import Semaphore

    trava_salas = Semaphore()
elif socketio.async_mode.startswith("gevent"):
    from gevent.lock import Semaphore

    trava_salas = Semaphore()
else:
    trava_salas = Lock()

#informações de partida
TOTAL_RODADAS = 7
TEMPO_POR_TURNO = 15
TEMPO_RECONEXAO = 10
TENTATIVAS_POR_PERGUNTA = 2

#decorador para aplicar a trava a várias funções sem repetir o mesmo trecho de código
def sincronizar_salas(func):
    @wraps(func)
    def executar(*args, **kwargs):
        with trava_salas:
            return func(*args, **kwargs)
    return executar

#sorteia um código de cinco dígitos até encontrar um que esteja disponível
def gerar_codigo_sala():
    while True:
        codigo = str(random.randint(10000, 99999))
        if codigo not in salas:
            return codigo


# Estado da sala e da partida
def reiniciar_espera(sala):
    sala["em_jogo"] = False
    sala["rodada_atual"] = 0
    sala["fase"] = "espera"
    sala["pergunta_atual"] = None
    sala["historico_respostas"] = []
    sala["ultimas_respostas"] = {}
    sala["ordem_turnos"] = []
    sala["indice_turno"] = 0
    sala["mostrar_ranking_final"] = False
    sala["aviso_rodada"] = ""
    sala["resposta_revelada"] = None
    sala["fila_perguntas"] = []
    sala["turno_id"] = None
    sala["abertura_id"] = None
    for jogador in sala["jogadores"].values():
        jogador["pontos"] = 0


def montar_ranking(codigo):
    jogadores = salas[codigo]["jogadores"].values()
    return sorted(jogadores, key=lambda jogador: jogador["pontos"], reverse=True)


def obter_turno_token(sala):
    if sala["em_jogo"] and sala["resposta_revelada"] is None:
        return sala["ordem_turnos"][sala["indice_turno"]]
    return ""


def serializar_sala(codigo):
    sala = salas[codigo]
    turno_token = obter_turno_token(sala)
    turno_nome = sala["jogadores"][turno_token]["nome"] if turno_token in sala["jogadores"] else ""

    return {
        "criador_token": sala["criador_token"],
        "criador_nome": sala["jogadores"][sala["criador_token"]]["nome"],
        "jogadores": [
            {
                "token": token,
                "nome": dados["nome"],
                "pontos": dados["pontos"]
            }
            for token, dados in sala["jogadores"].items()
        ],
        "mensagens": sala["mensagens"],
        "em_jogo": sala["em_jogo"],
        "rodada_atual": sala["rodada_atual"],
        "total_rodadas": TOTAL_RODADAS,
        "fase": sala["fase"],
        "tempo_por_turno": TEMPO_POR_TURNO,
        "turno_id": sala.get("turno_id") if turno_token else None,
        "tempo_restante_ms": max(0, round((sala.get("prazo_turno", 0) - monotonic()) * 1000)) if turno_token else 0,
        "tentativa_atual": sala.get("tentativa_atual", 1),
        "tentativas_por_pergunta": TENTATIVAS_POR_PERGUNTA,
        "pergunta_atual": sala["pergunta_atual"]["pergunta"] if sala["pergunta_atual"] else "",
        "historico_respostas": sala["historico_respostas"] if sala["em_jogo"] else [],
        "turno_token": turno_token,
        "turno_nome": turno_nome,
        "aviso_rodada": sala.get("aviso_rodada", ""),
        "ranking": [{"nome": jogador["nome"], "pontos": jogador["pontos"]}
                    for jogador in montar_ranking(codigo)] if sala["mostrar_ranking_final"] else [],
        "mostrar_ranking_final": sala["mostrar_ranking_final"]
    }


def emitir_estado_sala(codigo):
    socketio.emit("estado_sala", serializar_sala(codigo), to=codigo)


def iniciar_cronometro(codigo):
    sala = salas[codigo]
    turno_id = secrets.token_urlsafe(12)
    sala["turno_id"] = turno_id
    sala["prazo_turno"] = monotonic() + TEMPO_POR_TURNO
    socketio.start_background_task(aguardar_prazo_turno, codigo, turno_id)


def aguardar_prazo_turno(codigo, turno_id):
    socketio.sleep(TEMPO_POR_TURNO)
    with trava_salas:
        sala = salas.get(codigo)
        if sala and sala.get("turno_id") == turno_id and obter_turno_token(sala):
            tempo_esgotado(codigo)


def iniciar_rodada(codigo):
    sala = salas[codigo]

    sala["pergunta_atual"] = sala["fila_perguntas"].pop()
    sala["tentativa_atual"] = 1
    sala["historico_respostas"] = []
    sala["ultimas_respostas"] = {}
    sala["aviso_rodada"] = ""
    sala["resposta_revelada"] = None
    sala["ordem_turnos"] = list(sala["jogadores"])
    random.shuffle(sala["ordem_turnos"])
    sala["indice_turno"] = 0
    iniciar_cronometro(codigo)

    emitir_estado_sala(codigo)


def frase_por_proximidade(resposta, correta):
    diferenca = abs(correta - resposta)
    proporcao = diferenca / max(abs(correta), 1)
    if diferenca == 0:
        return "Acertou em cheio!"
    if proporcao <= 0.05 or diferenca <= 2:
        return "Está mais quente que vulcão!"
    if proporcao <= 0.15 or diferenca <= 5:
        return "Está quente!"
    if proporcao <= 0.35 or diferenca <= 15:
        return "Está morno."
    direcao = "alto" if resposta > correta else "baixo"
    if proporcao <= 0.75:
        return f"Está frio! Chutou muito {direcao}."
    return f"Está congelando! Chutou {direcao} demais."


def calcular_pontos(resposta_jogador, resposta_correta):
    diferenca = abs(resposta_correta - resposta_jogador)
    base = max(abs(resposta_correta), 1)
    proporcao = diferenca / base

    if diferenca == 0:
        return 100
    if proporcao <= 0.05 or diferenca <= 2:
        return 80
    if proporcao <= 0.10 or diferenca <= 5:
        return 65
    if proporcao <= 0.25 or diferenca <= 15:
        return 45
    if proporcao <= 0.50:
        return 25
    if proporcao <= 1.00:
        return 10
    return 5


def avancar_turno(codigo):
    sala = salas[codigo]

    sala["indice_turno"] += 1
    continuar_turnos(codigo, novo_turno=True)


def continuar_turnos(codigo, novo_turno=False):
    sala = salas[codigo]
    if sala["indice_turno"] >= len(sala["ordem_turnos"]):
        if sala["tentativa_atual"] >= TENTATIVAS_POR_PERGUNTA:
            encerrar_rodada(codigo)
            return
        sala["tentativa_atual"] += 1
        sala["indice_turno"] = 0
        novo_turno = True
    if novo_turno:
        iniciar_cronometro(codigo)
    emitir_estado_sala(codigo)


def encerrar_rodada(codigo, acertou=None):
    sala = salas[codigo]
    pergunta = sala["pergunta_atual"]
    correta = pergunta["resposta_correta"]
    sala["resposta_revelada"] = correta
    sala["aviso_rodada"] = (
        f"{acertou} acertou a resposta! {correta}"
        if acertou else f"Fim das tentativas. A resposta era {correta}."
    )
    historico = []
    por_tempo = {
        tentativa["nome"] for tentativa in sala["historico_respostas"]
        if tentativa.get("tempo_esgotado")
    }
    for token, jogador in sala["jogadores"].items():
        resposta = sala["ultimas_respostas"].get(token)
        pontos = calcular_pontos(resposta, correta) if resposta is not None else 0
        jogador["pontos"] += pontos
        if resposta is None:
            frase = "Tempo esgotado." if jogador["nome"] in por_tempo else "Não respondeu nesta rodada."
        else:
            frase = frase_por_proximidade(resposta, correta)
        historico.append({
            "nome": jogador["nome"],
            "resposta": resposta,
            "pontos_recebidos": pontos,
            "frase": frase,
            "acertou": resposta == correta,
        })
    sala["historico_respostas"] = historico
    emitir_estado_sala(codigo)
    socketio.start_background_task(concluir_revelacao, codigo, sala["turno_id"])


def concluir_revelacao(codigo, turno_id):
    socketio.sleep(3)
    with trava_salas:
        sala = salas.get(codigo)
        if sala and sala["em_jogo"] and sala["turno_id"] == turno_id:
            finalizar_ou_continuar(codigo)


def verificar_empate_no_topo(codigo):
    ranking = montar_ranking(codigo)
    if len(ranking) < 2:
        return False
    return ranking[0]["pontos"] == ranking[1]["pontos"]


def mostrar_resultado_final(codigo):
    sala = salas[codigo]
    sala.update(em_jogo=False, mostrar_ranking_final=True, aviso_rodada="")
    emitir_estado_sala(codigo)


def finalizar_ou_continuar(codigo):
    sala = salas[codigo]
    rodada = sala["rodada_atual"]
    fim_do_bloco = rodada >= TOTAL_RODADAS and (rodada - TOTAL_RODADAS) % 2 == 0
    if not sala["fila_perguntas"] or (fim_do_bloco and not verificar_empate_no_topo(codigo)):
        mostrar_resultado_final(codigo)
        return

    sala["rodada_atual"] += 1
    if rodada >= TOTAL_RODADAS:
        sala["fase"] = "desempate"
    iniciar_rodada(codigo)

# Páginas e formulários
@app.route("/")
def index():
    return renderizar_inicio()


def renderizar_inicio(erro=None):
    return render_template(
        "inicio.html",
        usuario_logado=session.get("username") if session.get("convidado_id") else None,
        erro=erro,
    )

@app.route("/convidado", methods=["POST"])
def entrar_como_convidado():
    validar_csrf()
    if session.get("convidado_id") is not None:
        return redirect(url_for("lobby"))
    apelido = request.form.get("apelido", "")
    if not apelido_valido(apelido):
        return renderizar_inicio(REGRA_APELIDO), 400
    session.clear()
    session["convidado_id"] = secrets.token_urlsafe(24)
    session["username"] = apelido
    return redirect(url_for("lobby"))


@app.route("/logout", methods=["POST"])
def logout():
    validar_csrf()
    session.clear()
    return redirect(url_for("index"))

@app.route("/sobre")
def sobre():
    return render_template("sobre.html")

@app.route("/lobby")
@exigir_jogador
def lobby():
    return render_template("lobby.html", nome=session["username"])

@app.route("/configurar_partida")
@exigir_jogador
def configurar_partida():
    return render_template("configurar_partida.html", nome=session["username"])

@app.route("/criar_sala", methods=["POST"])
@exigir_jogador
def criar_sala():
    validar_csrf()
    nome = session["username"]
    tema = request.form.get("tema", "aleatorio").strip()
    dificuldade = request.form.get("dificuldade", "aleatorio").strip()
    if tema not in (*TEMAS, "aleatorio") or dificuldade not in (*NIVEIS, "aleatorio"):
        abort(400, description="Tema ou dificuldade inválidos.")

    try:
        perguntas = buscar_perguntas(tema, dificuldade)
    except ErroBanco:
        app.logger.exception("Erro ao consultar as perguntas no MySQL")
        return render_template(
            "configurar_partida.html",
            erro="Não foi possível buscar as perguntas. Confira se o MySQL está ligado e tente novamente."
        ), 503

    if len(perguntas) < TOTAL_RODADAS:
        return render_template(
            "configurar_partida.html",
            nome=nome,
            erro="Não há perguntas suficientes para esse tema e dificuldade."
        )

    token = secrets.token_urlsafe(16)
    sala = {
        "criador_token": token,
        "tema": tema,
        "dificuldade": dificuldade,
        "jogadores": {
            token: {
                "nome": nome,
                "identidade": session.get("convidado_id"),
                "pontos": 0,
            }
        },
        "mensagens": [f"{nome} criou a sala."],
        "banco_perguntas": perguntas,
    }
    reiniciar_espera(sala)
    with trava_salas:
        codigo = gerar_codigo_sala()
        salas[codigo] = sala
    return redirect(url_for("visualizar_sala", codigo=codigo), code=303)

@app.route("/sala/<codigo>")
@exigir_jogador
@sincronizar_salas
def visualizar_sala(codigo):
    sala = salas.get(codigo)
    identidade = session.get("convidado_id")
    if sala:
        for token, jogador in sala["jogadores"].items():
            if jogador["identidade"] == identidade:
                return render_template("sala.html", nome=jogador["nome"], codigo=codigo, token=token, sala=sala)
    return render_template("entrar_sala.html", nome=session["username"], erro="Sua vaga nesta sala não está mais disponível."), 404

@app.route("/pagina_entrar_sala")
@exigir_jogador
def pagina_entrar_sala():
    return render_template("entrar_sala.html", nome=session["username"])

@app.route("/entrar_sala", methods=["POST"])
@exigir_jogador
@sincronizar_salas
def entrar_sala():
    validar_csrf()
    nome = session["username"]
    codigo = request.form.get("codigo", "").strip()
    if codigo == "":
        return render_template("entrar_sala.html", nome=nome, erro="Digite o código da sala.")
    if codigo not in salas:
        return render_template("entrar_sala.html", nome=nome, erro="Sala não encontrada.")

    sala = salas[codigo]
    identidade = session.get("convidado_id")
    for dados in sala["jogadores"].values():
        if dados["identidade"] == identidade:
            return redirect(url_for("visualizar_sala", codigo=codigo), code=303)

    if sala["em_jogo"] or sala["mostrar_ranking_final"]:
        return render_template("entrar_sala.html", nome=nome, erro="Aguarde a sala voltar para a tela de espera.")

    if any(dados["nome"].casefold() == nome.casefold() for dados in sala["jogadores"].values()):
        return render_template("entrar_sala.html", nome=nome, erro="Esse nome já está em uso nesta sala.")

    token = secrets.token_urlsafe(16)
    sala["jogadores"][token] = {
        "nome": nome,
        "identidade": identidade,
        "pontos": 0,
    }
    sala["mensagens"].append(f"{nome} entrou na sala.")
    return redirect(url_for("visualizar_sala", codigo=codigo), code=303)


# Eventos recebidos do navegador
@socketio.on("connect")
def ao_conectar(auth=None):
    if session.get("convidado_id") is None:
        return False


@socketio.on("entrar_socket_sala")
@sincronizar_salas
def entrar_socket_sala(dados):
    if not isinstance(dados, dict):
        return False
    codigo = dados.get("codigo")
    token = dados.get("token")

    if not isinstance(codigo, str) or not isinstance(token, str) or not jogador_autorizado(codigo, token):
        return False

    if request.sid in jogadores_por_socket:
        return jogadores_por_socket[request.sid] == (codigo, token)

    join_room(codigo)
    jogadores_por_socket[request.sid] = (codigo, token)
    reconexoes_pendentes.pop((codigo, token), None)
    emitir_estado_sala(codigo)
    return True


@socketio.on("iniciar_partida")
@sincronizar_salas
def iniciar_partida_socket():
    participante = jogadores_por_socket.get(request.sid)
    if not participante:
        return
    codigo, token = participante

    sala = salas[codigo]

    if token != sala["criador_token"]:
        emit("erro_jogo", {"mensagem": "Somente a criadora pode iniciar a partida."}, room=request.sid)
        return

    if sala["em_jogo"] or sala["mostrar_ranking_final"]:
        return

    conectados = {token for sala_codigo, token in jogadores_por_socket.values() if sala_codigo == codigo}
    if len(conectados) < 2:
        emit("erro_jogo", {"mensagem": "É necessário pelo menos 2 jogadores para iniciar."}, room=request.sid)
        return

    fila = random.sample(sala["banco_perguntas"], len(sala["banco_perguntas"]))
    aberturas = {outra["abertura_id"] for outra in salas.values() if outra["em_jogo"]}
    for indice, pergunta in enumerate(fila):
        if pergunta["id"] not in aberturas:
            fila.append(fila.pop(indice))
            break
    else:
        emit("erro_jogo", {"mensagem": "As perguntas iniciais estão em uso. Tente em instantes."})
        return

    sala.update(em_jogo=True, rodada_atual=1, fase="normal",
                fila_perguntas=fila, abertura_id=fila[-1]["id"])
    iniciar_rodada(codigo)


@socketio.on("enviar_resposta")
@sincronizar_salas
def enviar_resposta(dados=None):
    participante = jogadores_por_socket.get(request.sid)
    if not participante:
        return
    codigo, token = participante
    if not isinstance(dados, dict):
        return
    resposta_texto = str(dados.get("resposta", "")).strip()

    sala = salas[codigo]

    if not sala["em_jogo"]:
        return

    if resposta_texto == "":
        emit("erro_jogo", {"mensagem": "Digite uma resposta."}, room=request.sid)
        return

    if not re.fullmatch(r"-?[0-9]{1,15}", resposta_texto):
        emit("erro_jogo", {"mensagem": "Digite um número inteiro de até 15 algarismos."}, room=request.sid)
        return

    turno_token = obter_turno_token(sala)

    if token != turno_token:
        emit("erro_jogo", {"mensagem": "Ainda não é a sua vez."}, room=request.sid)
        return

    if dados.get("turno_id") != sala.get("turno_id"):
        return
    if monotonic() >= sala["prazo_turno"]:
        tempo_esgotado(codigo)
        return

    resposta = int(resposta_texto)
    correta = sala["pergunta_atual"]["resposta_correta"]
    nome_jogador = sala["jogadores"][token]["nome"]

    sala["ultimas_respostas"][token] = resposta

    if resposta == correta:
        encerrar_rodada(codigo, acertou=nome_jogador)
        return

    sala["historico_respostas"].append({
        "nome": nome_jogador,
        "resposta": resposta,
        "pontos_recebidos": 0,
        "frase": frase_por_proximidade(resposta, correta),
        "acertou": False
    })

    avancar_turno(codigo)


def tempo_esgotado(codigo):
    sala = salas[codigo]
    token = obter_turno_token(sala)
    nome_jogador = sala["jogadores"][token]["nome"]
    sala["historico_respostas"].append({
        "nome": nome_jogador,
        "resposta": None,
        "pontos_recebidos": 0,
        "frase": "Tempo esgotado.",
        "tempo_esgotado": True,
        "acertou": False
    })

    avancar_turno(codigo)


@socketio.on("voltar_para_espera")
@sincronizar_salas
def voltar_para_espera():
    participante = jogadores_por_socket.get(request.sid)
    if not participante:
        return
    codigo, token = participante

    sala = salas[codigo]
    if token != sala["criador_token"] or not sala["mostrar_ranking_final"]:
        return
    reiniciar_espera(sala)
    sala["mensagens"].append("Os jogadores voltaram para a sala de espera.")
    emitir_estado_sala(codigo)


@socketio.on("sair_da_sala")
@sincronizar_salas
def sair_da_sala_socket():
    participante = jogadores_por_socket.get(request.sid)
    if not participante:
        return
    codigo, token = participante
    for sid, inscrito in list(jogadores_por_socket.items()):
        if inscrito == participante:
            leave_room(codigo, sid=sid)
            del jogadores_por_socket[sid]
    remover_jogador(codigo, token)


@socketio.on("disconnect")
@sincronizar_salas
def ao_desconectar(motivo=None):
    participante = jogadores_por_socket.pop(request.sid, None)
    if participante and participante not in jogadores_por_socket.values():
        reserva = object()
        reconexoes_pendentes[participante] = reserva
        socketio.start_background_task(expirar_reconexao, participante, reserva)


def expirar_reconexao(participante, reserva):
    socketio.sleep(TEMPO_RECONEXAO)
    with trava_salas:
        if reconexoes_pendentes.get(participante) is reserva:
            remover_jogador(*participante)


def remover_jogador(codigo, token):
    reconexoes_pendentes.pop((codigo, token), None)
    sala = salas.get(codigo)
    if sala is None:
        return
    jogador = sala["jogadores"].pop(token, None)
    if jogador is None:
        return
    nome = jogador["nome"]
    sala["ultimas_respostas"].pop(token, None)

    if len(sala["jogadores"]) == 0:
        del salas[codigo]
        return

    if not sala["em_jogo"]:
        sala["mensagens"].append(f"{nome} saiu da sala.")

    if sala["criador_token"] == token:
        novo_criador = next(iter(sala["jogadores"]))
        sala["criador_token"] = novo_criador
        sala["mensagens"].append(f"{sala['jogadores'][novo_criador]['nome']} agora é a pessoa criadora da sala.")

    if sala["em_jogo"] and len(sala["jogadores"]) < 2:
        aviso = f"{nome} saiu da partida. Voltamos à sala de espera."
        reiniciar_espera(sala)
        emitir_estado_sala(codigo)
        socketio.emit("aviso_saida", {"mensagem": aviso}, to=codigo)
        return

    if sala["em_jogo"]:
        socketio.emit("aviso_saida", {"mensagem": f"{nome} saiu da partida."}, to=codigo)

    if sala["em_jogo"] and token in sala["ordem_turnos"]:
        era_a_vez = obter_turno_token(sala) == token
        indice_removido = sala["ordem_turnos"].index(token)
        sala["ordem_turnos"].remove(token)
        if indice_removido < sala["indice_turno"]:
            sala["indice_turno"] -= 1
        if sala.get("resposta_revelada") is None:
            continuar_turnos(codigo, novo_turno=era_a_vez)
            return

    emitir_estado_sala(codigo)

if __name__ == "__main__":
    socketio.run(app, host=os.environ.get("QUIZ_HOST") or ("0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"),
                 port=int(os.environ.get("PORT", "5000")), allow_unsafe_werkzeug=True)
