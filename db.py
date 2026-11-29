import os
import mysql.connector

TEMAS = ("Geografia", "Biologia", "Esporte", "Historia")
NIVEIS = ("facil", "media", "dificil")

def conectar_banco():
    return mysql.connector.connect(
        host=os.environ.get("DB_HOST", "localhost"),
        user=os.environ.get("DB_USER", "root"),
        password=os.environ.get("DB_PASSWORD", ""),
        database=os.environ.get("DB_NAME", "quiz_guias"),
        port=int(os.environ.get("DB_PORT") or 3306),
        connection_timeout=5
    )

def buscar_perguntas(tema, dificuldade):
    sql = """
        SELECT id, tema, dificuldade, pergunta, resposta_correta
        FROM perguntas
        WHERE tema IN (%s, %s, %s, %s)
          AND dificuldade IN (%s, %s, %s)
    """
    valores = [*TEMAS, *NIVEIS]

    if tema != "aleatorio":
        sql += " AND tema = %s"
        valores.append(tema)

    if dificuldade != "aleatorio":
        sql += " AND dificuldade = %s"
        valores.append(dificuldade)

    with conectar_banco() as conexao:
        with conexao.cursor(dictionary=True) as cursor:
            cursor.execute(sql, valores)
            return cursor.fetchall()
