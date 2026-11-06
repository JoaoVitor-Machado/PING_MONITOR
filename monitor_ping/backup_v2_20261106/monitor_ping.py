"""
Monitor de Ping v2.0 (05/11/2026)

Monitora o link principal das filiais: a cada N segundos manda 5 pings para
cada filial, guarda latencia, perda de pacotes e jitter em SQLite, mostra o
painel em http://<servidor>:8765 (visao geral, pagina por filial com graficos,
calendario de disponibilidade, relatorio mensal por filial e por operadora) e
manda e-mail quando uma filial cai (N rodadas seguidas sem resposta), quando
volta, e um resumo diario.

So usa a biblioteca padrao do Python (3.10+). Windows.

v2.0 (05/11/2026): filiais com operadora/circuito/contato; 5 pings por rodada
     (perda e jitter); resumo por dia guardado para sempre (calendario e SLA);
     meta de disponibilidade (97%); relatorio mensal com variacao contra o mes
     anterior; resumo diario por e-mail; senha no painel; link do e-mail com o
     nome do servidor; painel em arquivo separado (painel.html).
v1.0 (05/11/2026): primeira versao.

Uso:
    pythonw monitor_ping.py                 (segundo plano, abre o navegador)
    python  monitor_ping.py --sem-navegador (com console, para ver o log)
    python  monitor_ping.py --teste-email   (manda um e-mail de teste e sai)
"""
VERSAO = "2.0"

import argparse
import base64
import configparser
import csv
import hmac
import html
import io
import json
import logging
import re
import smtplib
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("monitor")
PASTA_PROGRAMA = Path(__file__).resolve().parent

CONFIG_PADRAO = """\
[monitor]
# segundos entre uma rodada de ping e a proxima
intervalo = 60
# pings enviados por rodada para cada filial (mede perda e jitter)
pings_por_rodada = 5
# rodadas seguidas sem nenhuma resposta para considerar a filial FORA (e mandar o e-mail)
falhas_para_alerta = 3
# tempo maximo de espera de cada ping, em milissegundos
timeout_ms = 1000
# meta de disponibilidade em % (colore o calendario e o relatorio)
meta_disponibilidade = 97
# dias de historico de cada ping guardados (o resumo por dia fica para sempre)
dias_historico = 90

[web]
# 127.0.0.1 = so esta maquina abre o painel; 0.0.0.0 = qualquer maquina da rede (servidor)
endereco = 127.0.0.1
porta = 8765
# usuario e senha do painel; em branco = sem senha
usuario =
senha =
# link do painel que vai nos e-mails; em branco = http://<nome desta maquina>:<porta>
link_painel =

[email]
# troque para sim depois de preencher os dados abaixo
ativo = nao
servidor = smtp.seudominio.com.br
porta = 587
# seguranca: starttls (porta 587), ssl (porta 465) ou nenhuma (porta 25)
seguranca = starttls
usuario =
senha =
remetente = monitor@seudominio.com.br
# varios destinatarios separados por virgula
destinatarios = ti@seudominio.com.br

[resumo]
# e-mail diario com a disponibilidade do dia anterior (tambem serve de sinal de vida do monitor)
ativo = sim
hora = 08:00
"""

RE_TEMPO = re.compile(r"(?:tempo|time)\s*[=<]\s*(\d+)\s*ms", re.I)
RE_ENDERECO = re.compile(r"^[A-Za-z0-9:][A-Za-z0-9.\-:%]{0,252}$")  # nunca comecar com '-' (viraria opcao do ping)
CREATE_NO_WINDOW = 0x08000000
FMT = "%Y-%m-%d %H:%M:%S"
CAMPOS_FILIAL = ("nome", "endereco", "operadora", "circuito", "velocidade", "contato", "obs")


def agora():
    return datetime.now().strftime(FMT)


def fmt_duracao(seg):
    if not seg:
        return ""
    seg = int(seg)
    d, seg = divmod(seg, 86400)
    h, seg = divmod(seg, 3600)
    m, s = divmod(seg, 60)
    if d:
        return f"{d}d {h}h{m:02d}m"
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def num_br(v, casas=1):
    if v is None:
        return ""
    return f"{v:.{casas}f}".replace(".", ",")


# ---------------------------------------------------------------- config
class Config:
    def __init__(self, arq: Path):
        if not arq.exists():
            arq.write_text(CONFIG_PADRAO, encoding="utf-8")
        cp = configparser.ConfigParser(interpolation=None)
        cp.read_string(CONFIG_PADRAO)  # padroes; o arquivo sobrescreve
        cp.read(arq, encoding="utf-8")
        m, w, e, r = cp["monitor"], cp["web"], cp["email"], cp["resumo"]
        self.intervalo = max(10, m.getint("intervalo"))
        self.pings_por_rodada = min(10, max(1, m.getint("pings_por_rodada")))
        self.falhas_para_alerta = max(1, m.getint("falhas_para_alerta"))
        self.timeout_ms = max(100, m.getint("timeout_ms"))
        self.meta = float(m.get("meta_disponibilidade").replace(",", "."))
        self.dias_historico = max(1, m.getint("dias_historico"))
        self.web_endereco = w.get("endereco").strip()
        self.web_porta = w.getint("porta")
        self.web_usuario = w.get("usuario").strip()
        self.web_senha = w.get("senha")
        self.link_painel = w.get("link_painel").strip() or f"http://{socket.gethostname()}:{self.web_porta}"
        self.email_ativo = e.get("ativo").strip().lower() in ("sim", "s", "1", "true", "yes")
        self.smtp_servidor = e.get("servidor").strip()
        self.smtp_porta = e.getint("porta")
        self.smtp_seguranca = e.get("seguranca").strip().lower()
        self.smtp_usuario = e.get("usuario").strip()
        self.smtp_senha = e.get("senha")
        self.remetente = e.get("remetente").strip()
        self.destinatarios = [x.strip() for x in e.get("destinatarios").split(",") if x.strip()]
        self.resumo_ativo = r.get("ativo").strip().lower() in ("sim", "s", "1", "true", "yes")
        hh, mm = r.get("hora").strip().split(":")
        self.resumo_hora = (int(hh), int(mm))


# ---------------------------------------------------------------- banco
class Banco:
    def __init__(self, arq: Path):
        self.con = sqlite3.connect(arq, check_same_thread=False, isolation_level=None)
        self.con.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.con.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS hosts (
                    id INTEGER PRIMARY KEY,
                    endereco TEXT NOT NULL UNIQUE,
                    nome TEXT NOT NULL DEFAULT '',
                    ativo INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'NOVO',
                    falhas INTEGER NOT NULL DEFAULT 0,
                    primeira_falha TEXT,
                    ultimo_ping TEXT,
                    ultimo_ms REAL,
                    criado_em TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pings (
                    host_id INTEGER NOT NULL,
                    ts TEXT NOT NULL,
                    ok INTEGER NOT NULL,
                    ms REAL
                );
                CREATE INDEX IF NOT EXISTS ix_pings ON pings(ts, host_id);
                CREATE INDEX IF NOT EXISTS ix_pings_host ON pings(host_id, ts);
                CREATE TABLE IF NOT EXISTS eventos (
                    id INTEGER PRIMARY KEY,
                    host_id INTEGER NOT NULL,
                    ts TEXT NOT NULL,
                    tipo TEXT NOT NULL,
                    duracao_s INTEGER,
                    detalhe TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS ix_eventos ON eventos(ts);
                CREATE TABLE IF NOT EXISTS diario (
                    host_id INTEGER NOT NULL,
                    dia TEXT NOT NULL,
                    rodadas INTEGER NOT NULL,
                    rodadas_ok INTEGER NOT NULL,
                    ms_media REAL,
                    ms_max REAL,
                    perda_media REAL,
                    jitter_media REAL,
                    quedas INTEGER NOT NULL DEFAULT 0,
                    fora_s INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (host_id, dia)
                );
                CREATE TABLE IF NOT EXISTS estado (chave TEXT PRIMARY KEY, valor TEXT);
                """
            )
            # migracao da v1: colunas novas
            col_h = {r[1] for r in self.con.execute("PRAGMA table_info(hosts)")}
            for c in ("operadora", "circuito", "velocidade", "contato", "obs"):
                if c not in col_h:
                    self.con.execute(f"ALTER TABLE hosts ADD COLUMN {c} TEXT NOT NULL DEFAULT ''")
            col_p = {r[1] for r in self.con.execute("PRAGMA table_info(pings)")}
            for c, t in (("enviados", "INTEGER"), ("recebidos", "INTEGER"), ("perda", "REAL"), ("jitter", "REAL")):
                if c not in col_p:
                    self.con.execute(f"ALTER TABLE pings ADD COLUMN {c} {t}")
            # pings da v1 (1 por rodada): perda 0 ou 100
            self.con.execute("UPDATE pings SET enviados=1, recebidos=ok, perda=CASE WHEN ok=1 THEN 0 ELSE 100 END "
                             "WHERE enviados IS NULL")

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with self.lock:
            return self.con.execute(sql, args).lastrowid

    def get_estado(self, chave):
        r = self.q("SELECT valor FROM estado WHERE chave=?", (chave,))
        return r[0]["valor"] if r else None

    def set_estado(self, chave, valor):
        self.x("INSERT OR REPLACE INTO estado (chave, valor) VALUES (?,?)", (chave, valor))

    def agregar_dia(self, dia: str, intervalo: int):
        """Recalcula o resumo do dia (todas as filiais) a partir dos pings."""
        fim = (date.fromisoformat(dia) + timedelta(days=1)).isoformat()
        with self.lock:
            self.con.execute(
                """
                INSERT OR REPLACE INTO diario
                    (host_id, dia, rodadas, rodadas_ok, ms_media, ms_max, perda_media, jitter_media, quedas, fora_s)
                SELECT p.host_id, ?, COUNT(*), SUM(p.ok),
                       AVG(CASE WHEN p.ok=1 THEN p.ms END), MAX(CASE WHEN p.ok=1 THEN p.ms END),
                       AVG(p.perda), AVG(CASE WHEN p.ok=1 THEN p.jitter END),
                       (SELECT COUNT(*) FROM eventos e WHERE e.host_id=p.host_id AND e.tipo='CAIU'
                         AND e.ts >= ? AND e.ts < ?),
                       (COUNT(*) - SUM(p.ok)) * ?
                FROM pings p WHERE p.ts >= ? AND p.ts < ? GROUP BY p.host_id
                """, (dia, dia, fim, intervalo, dia, fim))


# ---------------------------------------------------------------- ping
def pingar(endereco: str, n: int, timeout_ms: int):
    """n pings. Retorna dict(enviados, recebidos, ms medio, perda %, jitter ms).
    'Host de destino inacessivel' vindo do roteador volta com codigo 0 no
    Windows, por isso conta as linhas de resposta com tempo, nao o codigo."""
    cmd = ["ping", "-n", str(n), "-w", str(timeout_ms), endereco]
    tempos = []
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=n * (timeout_ms / 1000 + 1) + 10,
                           creationflags=CREATE_NO_WINDOW)
        saida = r.stdout.decode("cp850", errors="replace")
        tempos = [float(t) for t in RE_TEMPO.findall(saida)][:n]
    except subprocess.TimeoutExpired:
        pass
    rec = len(tempos)
    jitter = None
    if rec >= 2:
        jitter = sum(abs(a - b) for a, b in zip(tempos, tempos[1:])) / (rec - 1)
    elif rec == 1:
        jitter = 0.0
    return dict(enviados=n, recebidos=rec, ms=sum(tempos) / rec if rec else None,
                perda=100.0 * (n - rec) / n, jitter=jitter)


# ---------------------------------------------------------------- e-mail
def enviar_email(cfg: Config, assunto: str, corpo: str, html_corpo: str = None, tentativas=3):
    if not cfg.email_ativo:
        log.info("E-mail desativado no config.ini; nao enviado: %s", assunto)
        return False, "e-mail desativado"
    if not cfg.destinatarios:
        return False, "sem destinatarios no config.ini"
    msg = EmailMessage()
    msg["Subject"] = assunto
    msg["From"] = cfg.remetente
    msg["To"] = ", ".join(cfg.destinatarios)
    msg.set_content(corpo)
    if html_corpo:
        msg.add_alternative(html_corpo, subtype="html")
    erro = ""
    for t in range(1, tentativas + 1):
        try:
            if cfg.smtp_seguranca == "ssl":
                smtp = smtplib.SMTP_SSL(cfg.smtp_servidor, cfg.smtp_porta, timeout=30,
                                        context=ssl.create_default_context())
            else:
                smtp = smtplib.SMTP(cfg.smtp_servidor, cfg.smtp_porta, timeout=30)
            with smtp:
                if cfg.smtp_seguranca == "starttls":
                    smtp.starttls(context=ssl.create_default_context())
                if cfg.smtp_usuario:
                    smtp.login(cfg.smtp_usuario, cfg.smtp_senha)
                smtp.send_message(msg)
            log.info("E-mail enviado: %s", assunto)
            return True, "e-mail enviado"
        except smtplib.SMTPAuthenticationError as ex:
            erro = f"usuario/senha do e-mail recusados: {ex}"
            break  # senha errada nao adianta repetir
        except Exception as ex:  # rede, servidor fora etc.
            erro = f"{type(ex).__name__}: {ex}"
            log.warning("Falha ao enviar e-mail (tentativa %d/%d): %s", t, tentativas, erro)
            if t < tentativas:
                time.sleep(20)
    log.error("E-mail NAO enviado (%s): %s", assunto, erro)
    return False, f"falha no e-mail: {erro}"


def descricao_filial(h):
    partes = [f"{h['nome'] or '-'} ({h['endereco']})"]
    extra = [x for x in (h.get("operadora"), h.get("circuito") and f"circuito {h['circuito']}",
                         h.get("contato") and f"suporte {h['contato']}") if x]
    if extra:
        partes.append("        " + " | ".join(extra))
    return "\n".join(partes)


# ---------------------------------------------------------------- monitor
class Monitor(threading.Thread):
    def __init__(self, cfg: Config, db: Banco):
        super().__init__(daemon=True, name="monitor")
        self.cfg, self.db = cfg, db
        self.parar = threading.Event()
        self.acordar = threading.Event()
        self.ultima_rodada = None
        self.ultima_limpeza = 0.0
        self.dia_atual = date.today().isoformat()

    def run(self):
        log.info("Monitor iniciado: intervalo %ss, %d pings por rodada, alerta com %d rodadas sem resposta",
                 self.cfg.intervalo, self.cfg.pings_por_rodada, self.cfg.falhas_para_alerta)
        self.recalcular_diario()
        while not self.parar.is_set():
            inicio = time.monotonic()
            try:
                self.rodada()
                self.virada_de_dia()
                self.resumo_diario()
                self.limpar_historico()
            except Exception:
                log.exception("Erro na rodada de ping")
            espera = max(1.0, self.cfg.intervalo - (time.monotonic() - inicio))
            self.acordar.wait(espera)
            self.acordar.clear()

    def recalcular_diario(self):
        """Na partida: refaz o resumo de todo dia que tem ping guardado."""
        dias = [r["d"] for r in self.db.q("SELECT DISTINCT substr(ts,1,10) d FROM pings")]
        for d in dias:
            self.db.agregar_dia(d, self.cfg.intervalo)
        if dias:
            log.info("Resumo diario recalculado: %d dia(s)", len(dias))

    def virada_de_dia(self):
        hoje = date.today().isoformat()
        if hoje != self.dia_atual:
            self.db.agregar_dia(self.dia_atual, self.cfg.intervalo)  # fecha o dia anterior
            self.dia_atual = hoje

    def limpar_historico(self):
        if self.ultima_limpeza and time.monotonic() - self.ultima_limpeza < 6 * 3600:
            return
        self.ultima_limpeza = time.monotonic()
        corte = (datetime.now() - timedelta(days=self.cfg.dias_historico)).strftime(FMT)
        self.db.x("DELETE FROM pings WHERE ts < ?", (corte,))

    def rodada(self):
        hosts = self.db.q("SELECT * FROM hosts WHERE ativo = 1")
        if hosts:
            with ThreadPoolExecutor(max_workers=min(32, len(hosts))) as ex:
                resultados = list(ex.map(
                    lambda h: pingar(h["endereco"], self.cfg.pings_por_rodada, self.cfg.timeout_ms), hosts))
            ts = agora()
            mudancas = [m for m in (self.registrar(h, r, ts) for h, r in zip(hosts, resultados)) if m]
            self.db.agregar_dia(ts[:10], self.cfg.intervalo)
            if mudancas:
                threading.Thread(target=self.alertar, args=(mudancas,), daemon=True).start()
        self.ultima_rodada = agora()

    def registrar(self, h, r, ts):
        """Grava a rodada e atualiza o estado da filial. Retorna a mudanca
        (CAIU/VOLTOU) quando houver."""
        atual = self.db.q("SELECT * FROM hosts WHERE id = ?", (h["id"],))
        if not atual or not atual[0]["ativo"]:
            return None  # removida/pausada durante a rodada
        h = atual[0]
        ok = r["recebidos"] > 0
        self.db.x("INSERT INTO pings (host_id, ts, ok, ms, enviados, recebidos, perda, jitter) "
                  "VALUES (?,?,?,?,?,?,?,?)",
                  (h["id"], ts, int(ok), r["ms"], r["enviados"], r["recebidos"], r["perda"], r["jitter"]))
        status_ant = h["status"]
        mudanca = None
        if ok:
            falhas, primeira, status = 0, None, "OK"
            if status_ant == "FORA":
                ini = datetime.strptime(h["primeira_falha"], FMT)
                dur = int((datetime.strptime(ts, FMT) - ini).total_seconds())
                eid = self.db.x("INSERT INTO eventos (host_id, ts, tipo, duracao_s) VALUES (?,?,?,?)",
                                (h["id"], ts, "VOLTOU", dur))
                mudanca = dict(evento_id=eid, tipo="VOLTOU", host=h, ts=ts, duracao_s=dur,
                               primeira_falha=h["primeira_falha"])
        else:
            falhas = h["falhas"] + 1
            primeira = h["primeira_falha"] if h["falhas"] else ts
            if status_ant == "FORA":
                status = "FORA"
            elif falhas >= self.cfg.falhas_para_alerta:
                status = "FORA"
                eid = self.db.x("INSERT INTO eventos (host_id, ts, tipo) VALUES (?,?,?)", (h["id"], ts, "CAIU"))
                mudanca = dict(evento_id=eid, tipo="CAIU", host=h, ts=ts, falhas=falhas, primeira_falha=primeira)
            else:
                status = "FALHANDO"
        self.db.x("UPDATE hosts SET status=?, falhas=?, primeira_falha=?, ultimo_ping=?, ultimo_ms=? WHERE id=?",
                  (status, falhas, primeira, ts, r["ms"], h["id"]))
        if mudanca:
            log.warning("%s: %s (%s)", mudanca["tipo"], h["nome"] or h["endereco"], h["endereco"])
        return mudanca

    def alertar(self, mudancas):
        caiu = [m for m in mudancas if m["tipo"] == "CAIU"]
        voltou = [m for m in mudancas if m["tipo"] == "VOLTOU"]
        partes = []
        if caiu:
            partes.append("FORA: " + ", ".join(m["host"]["nome"] or m["host"]["endereco"] for m in caiu))
        if voltou:
            partes.append("VOLTOU: " + ", ".join(m["host"]["nome"] or m["host"]["endereco"] for m in voltou))
        assunto = "[Monitor Filiais] " + " | ".join(partes)
        linhas = []
        for m in caiu:
            linhas.append(f"FORA    {descricao_filial(m['host'])}\n"
                          f"        sem resposta desde {m['primeira_falha']} "
                          f"({m['falhas']} rodadas seguidas sem resposta)")
        for m in voltou:
            linhas.append(f"VOLTOU  {descricao_filial(m['host'])}\n"
                          f"        respondeu em {m['ts']}, ficou fora {fmt_duracao(m['duracao_s'])} "
                          f"(desde {m['primeira_falha']})")
        fora_agora = self.db.q("SELECT nome, endereco FROM hosts WHERE ativo=1 AND status='FORA' "
                               "ORDER BY nome, endereco")
        corpo = "\n\n".join(linhas)
        corpo += "\n\nFora neste momento: " + (
            ", ".join(x["nome"] or x["endereco"] for x in fora_agora) if fora_agora else "nenhuma")
        corpo += f"\n\nPainel: {self.cfg.link_painel}\n-- Monitor de Filiais v{VERSAO}"
        ok, detalhe = enviar_email(self.cfg, assunto, corpo)
        for m in mudancas:
            self.db.x("UPDATE eventos SET detalhe=? WHERE id=?", (detalhe, m["evento_id"]))

    def resumo_diario(self, forcar=False):
        """Uma vez por dia, depois da hora do config: e-mail com o dia anterior."""
        if not self.cfg.resumo_ativo and not forcar:
            return None
        hoje = date.today().isoformat()
        hh, mm = self.cfg.resumo_hora
        if not forcar:
            if datetime.now() < datetime.now().replace(hour=hh, minute=mm, second=0, microsecond=0):
                return None
            if self.db.get_estado("resumo_enviado") == hoje:
                return None
            if not self.db.q("SELECT 1 FROM hosts LIMIT 1"):
                return None
            self.db.set_estado("resumo_enviado", hoje)  # uma tentativa por dia (falha fica no log)
        ontem = (date.today() - timedelta(days=1)).isoformat()
        self.db.agregar_dia(ontem, self.cfg.intervalo)
        assunto, texto, html_corpo = montar_resumo(self.db, self.cfg, ontem)
        ok, detalhe = enviar_email(self.cfg, assunto, texto, html_corpo)
        self.db.set_estado("resumo_resultado", f"{agora()} {detalhe}")
        return ok, detalhe


# ---------------------------------------------------------------- consultas
def disp(rodadas, ok):
    return round(100.0 * ok / rodadas, 2) if rodadas else None


def resumo_periodo(db: Banco, dia_ini: str, dia_fim: str):
    """Disponibilidade e medias por filial entre dia_ini e dia_fim (inclusive), pelo resumo diario."""
    linhas = db.q(
        "SELECT host_id, SUM(rodadas) rod, SUM(rodadas_ok) ok, SUM(quedas) quedas, SUM(fora_s) fora_s, "
        "SUM(ms_media*rodadas_ok)/NULLIF(SUM(CASE WHEN ms_media IS NOT NULL THEN rodadas_ok END),0) ms, "
        "MAX(ms_max) ms_max, SUM(perda_media*rodadas)/SUM(rodadas) perda, "
        "SUM(jitter_media*rodadas_ok)/NULLIF(SUM(CASE WHEN jitter_media IS NOT NULL THEN rodadas_ok END),0) jitter "
        "FROM diario WHERE dia >= ? AND dia <= ? GROUP BY host_id", (dia_ini, dia_fim))
    return {r["host_id"]: r for r in linhas}


def mes_limites(mes: str):
    ini = date.fromisoformat(mes + "-01")
    prox = (ini.replace(day=28) + timedelta(days=4)).replace(day=1)
    return ini, prox - timedelta(days=1)


def mes_anterior(mes: str):
    ini, _ = mes_limites(mes)
    return (ini - timedelta(days=1)).strftime("%Y-%m")


def ler_mes(qs):
    m = (qs.get("mes") or [""])[0]
    if re.fullmatch(r"\d{4}-\d{2}", m):
        return m
    return date.today().strftime("%Y-%m")


def dados_geral(db: Banco, cfg: Config, mes: str):
    hoje = date.today()
    hosts = db.q("SELECT * FROM hosts ORDER BY nome COLLATE NOCASE, endereco")
    ult = {r["host_id"]: r for r in db.q(
        "SELECT p.host_id, p.perda, p.jitter FROM pings p JOIN (SELECT host_id, MAX(ts) ts FROM pings "
        "GROUP BY host_id) u ON u.host_id=p.host_id AND u.ts=p.ts")}
    r_hoje = resumo_periodo(db, hoje.isoformat(), hoje.isoformat())
    r_7 = resumo_periodo(db, (hoje - timedelta(days=6)).isoformat(), hoje.isoformat())
    r_30 = resumo_periodo(db, (hoje - timedelta(days=29)).isoformat(), hoje.isoformat())
    ini, fim = mes_limites(mes)
    r_mes = resumo_periodo(db, ini.isoformat(), fim.isoformat())
    cal = {}
    for r in db.q("SELECT host_id, dia, rodadas, rodadas_ok, quedas FROM diario WHERE dia >= ? AND dia <= ?",
                  (ini.isoformat(), fim.isoformat())):
        cal.setdefault(r["host_id"], {})[r["dia"]] = dict(d=disp(r["rodadas"], r["rodadas_ok"]), q=r["quedas"])
    filiais = []
    for h in hosts:
        f = {k: h[k] for k in ("id", "nome", "endereco", "operadora", "circuito", "velocidade", "contato", "obs",
                               "falhas", "ultimo_ping", "ultimo_ms")}
        f["ativo"] = bool(h["ativo"])
        f["status"] = h["status"] if h["ativo"] else "PAUSADO"
        f["fora_desde"] = h["primeira_falha"] if h["status"] == "FORA" else None
        f["perda"] = ult.get(h["id"], {}).get("perda")
        f["jitter"] = ult.get(h["id"], {}).get("jitter")
        for nome, r in (("hoje", r_hoje), ("d7", r_7), ("d30", r_30), ("mes", r_mes)):
            x = r.get(h["id"])
            f["disp_" + nome] = disp(x["rod"], x["ok"]) if x else None
        f["quedas_30"] = (r_30.get(h["id"]) or {}).get("quedas") or 0
        f["calendario"] = cal.get(h["id"], {})
        filiais.append(f)
    eventos = db.q("SELECT e.ts, e.tipo, e.duracao_s, e.detalhe, h.id host_id, h.nome, h.endereco FROM eventos e "
                   "JOIN hosts h ON h.id=e.host_id ORDER BY e.ts DESC, e.id DESC LIMIT 30")
    for e in eventos:
        e["duracao"] = fmt_duracao(e["duracao_s"])
    return dict(filiais=filiais, eventos=eventos, mes=mes, dias_mes=fim.day, hoje=hoje.isoformat())


def dados_filial(db: Banco, cfg: Config, hid: int, horas: float, mes: str):
    h = db.q("SELECT * FROM hosts WHERE id=?", (hid,))
    if not h:
        return None
    h = h[0]
    desde = (datetime.now() - timedelta(hours=horas)).strftime(FMT)
    balde = 300 if horas <= 24 else (1800 if horas <= 168 else 7200)
    serie = db.q(
        "SELECT datetime((CAST(strftime('%s', ts) AS INTEGER) / ?) * ?, 'unixepoch') t, COUNT(*) n, "
        "AVG(CASE WHEN ok=1 THEN ms END) ms, MAX(CASE WHEN ok=1 THEN ms END) ms_max, "
        "AVG(perda) perda, AVG(CASE WHEN ok=1 THEN jitter END) jitter, 100.0*AVG(ok) disp "
        "FROM pings WHERE host_id=? AND ts >= ? GROUP BY 1 ORDER BY 1", (balde, balde, hid, desde))
    ini, fim = mes_limites(mes)
    dias = db.q("SELECT * FROM diario WHERE host_id=? AND dia >= ? AND dia <= ? ORDER BY dia",
                (hid, ini.isoformat(), fim.isoformat()))
    for d in dias:
        d["disp"] = disp(d["rodadas"], d["rodadas_ok"])
        d["fora"] = fmt_duracao(d["fora_s"])
    ult30_ini = (date.today() - timedelta(days=29)).isoformat()
    dias30 = db.q("SELECT dia, rodadas, rodadas_ok FROM diario WHERE host_id=? AND dia >= ? ORDER BY dia",
                  (hid, ult30_ini))
    for d in dias30:
        d["disp"] = disp(d["rodadas"], d["rodadas_ok"])
    r_mes = resumo_periodo(db, ini.isoformat(), fim.isoformat()).get(hid)
    r_per = db.q("SELECT COUNT(*) rod, SUM(ok) ok, AVG(CASE WHEN ok=1 THEN ms END) ms, AVG(perda) perda, "
                 "AVG(CASE WHEN ok=1 THEN jitter END) jitter, MAX(CASE WHEN ok=1 THEN ms END) ms_max "
                 "FROM pings WHERE host_id=? AND ts >= ?", (hid, desde))[0]
    eventos = db.q("SELECT ts, tipo, duracao_s, detalhe FROM eventos WHERE host_id=? AND ts >= ? "
                   "ORDER BY ts DESC, id DESC LIMIT 200", (hid, (date.today() - timedelta(days=90)).isoformat()))
    for e in eventos:
        e["duracao"] = fmt_duracao(e["duracao_s"])
    f = {k: h[k] for k in ("id", "nome", "endereco", "operadora", "circuito", "velocidade", "contato", "obs",
                           "falhas", "ultimo_ping", "ultimo_ms", "criado_em")}
    f["ativo"] = bool(h["ativo"])
    f["status"] = h["status"] if h["ativo"] else "PAUSADO"
    f["fora_desde"] = h["primeira_falha"] if h["status"] == "FORA" else None
    periodo = dict(disp=disp(r_per["rod"], r_per["ok"] or 0), ms=r_per["ms"], ms_max=r_per["ms_max"],
                   perda=r_per["perda"], jitter=r_per["jitter"], rodadas=r_per["rod"])
    return dict(filial=f, serie=serie, balde=balde, dias=dias, dias30=dias30, mes=mes, dias_mes=fim.day,
                disp_mes=disp(r_mes["rod"], r_mes["ok"]) if r_mes else None, periodo=periodo, eventos=eventos,
                hoje=date.today().isoformat())


def dados_relatorio(db: Banco, cfg: Config, mes: str):
    ini, fim = mes_limites(mes)
    ant = mes_anterior(mes)
    aini, afim = mes_limites(ant)
    atual = resumo_periodo(db, ini.isoformat(), fim.isoformat())
    anterior = resumo_periodo(db, aini.isoformat(), afim.isoformat())
    hosts = db.q("SELECT * FROM hosts ORDER BY nome COLLATE NOCASE, endereco")
    filiais, ops = [], {}
    for h in hosts:
        a, p = atual.get(h["id"]), anterior.get(h["id"])
        da = disp(a["rod"], a["ok"]) if a else None
        dp = disp(p["rod"], p["ok"]) if p else None
        filiais.append(dict(
            id=h["id"], nome=h["nome"], endereco=h["endereco"], operadora=h["operadora"], circuito=h["circuito"],
            disp=da, disp_ant=dp, var=round(da - dp, 2) if da is not None and dp is not None else None,
            meta_ok=None if da is None else da >= cfg.meta,
            fora_s=a["fora_s"] if a else 0, fora=fmt_duracao(a["fora_s"]) if a else "",
            quedas=a["quedas"] if a else 0, quedas_ant=p["quedas"] if p else None,
            ms=a["ms"] if a else None, ms_ant=p["ms"] if p else None,
            perda=a["perda"] if a else None, jitter=a["jitter"] if a else None,
            rodadas=a["rod"] if a else 0))
        if a:
            o = ops.setdefault(h["operadora"] or "(sem operadora)",
                               dict(operadora=h["operadora"] or "(sem operadora)", filiais=0, rod=0, ok=0,
                                    quedas=0, fora_s=0, abaixo=0))
            o["filiais"] += 1
            o["rod"] += a["rod"]
            o["ok"] += a["ok"]
            o["quedas"] += a["quedas"]
            o["fora_s"] += a["fora_s"]
            o["abaixo"] += 1 if da is not None and da < cfg.meta else 0
    operadoras = []
    for o in sorted(ops.values(), key=lambda x: x["operadora"].lower()):
        o["disp"] = disp(o["rod"], o["ok"])
        o["fora"] = fmt_duracao(o["fora_s"])
        operadoras.append(o)
    return dict(mes=mes, mes_ant=ant, filiais=filiais, operadoras=operadoras)


def csv_relatorio(rel, meta):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow([f"Relatorio de disponibilidade - {rel['mes']} (meta {num_br(meta, 1)}%)"])
    w.writerow([])
    w.writerow(["Filial", "Endereco", "Operadora", "Circuito", "Disponibilidade %", f"Disponib. {rel['mes_ant']} %",
                "Variacao (p.p.)", "Meta", "Tempo indisponivel", "Quedas", "Latencia media ms",
                f"Latencia {rel['mes_ant']} ms", "Perda media %", "Jitter medio ms", "Rodadas medidas"])
    for f in rel["filiais"]:
        w.writerow([f["nome"], f["endereco"], f["operadora"], f["circuito"], num_br(f["disp"], 2),
                    num_br(f["disp_ant"], 2), num_br(f["var"], 2),
                    "" if f["meta_ok"] is None else ("atingida" if f["meta_ok"] else "ABAIXO"),
                    f["fora"], f["quedas"], num_br(f["ms"]), num_br(f["ms_ant"]), num_br(f["perda"], 2),
                    num_br(f["jitter"]), f["rodadas"]])
    w.writerow([])
    w.writerow(["Operadora", "Filiais", "Disponibilidade %", "Filiais abaixo da meta", "Quedas", "Tempo indisponivel"])
    for o in rel["operadoras"]:
        w.writerow([o["operadora"], o["filiais"], num_br(o["disp"], 2), o["abaixo"], o["quedas"], o["fora"]])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def montar_resumo(db: Banco, cfg: Config, dia: str):
    d = date.fromisoformat(dia)
    r_dia = resumo_periodo(db, dia, dia)
    r_mes = resumo_periodo(db, d.replace(day=1).isoformat(), dia)
    hosts = db.q("SELECT * FROM hosts WHERE ativo=1 ORDER BY nome COLLATE NOCASE, endereco")
    linhas = []
    for h in hosts:
        a, m = r_dia.get(h["id"]), r_mes.get(h["id"])
        linhas.append(dict(nome=h["nome"] or h["endereco"], operadora=h["operadora"], status=h["status"],
                           disp=disp(a["rod"], a["ok"]) if a else None,
                           disp_mes=disp(m["rod"], m["ok"]) if m else None,
                           quedas=a["quedas"] if a else 0, fora=fmt_duracao(a["fora_s"]) if a else "",
                           ms=a["ms"] if a else None, perda=a["perda"] if a else None))
    abaixo = [x for x in linhas if x["disp"] is not None and x["disp"] < cfg.meta]
    fora = [x for x in linhas if x["status"] == "FORA"]
    dia_br = d.strftime("%d/%m/%Y")
    assunto = f"[Monitor Filiais] Resumo {dia_br}: " + (
        f"{len(abaixo)} abaixo da meta" if abaixo else "todas dentro da meta") + (
        f", {len(fora)} fora agora" if fora else "")
    txt = [f"Resumo de {dia_br} (meta {num_br(cfg.meta, 1)}%)", ""]
    for x in linhas:
        txt.append(f"{x['nome']:<30} {num_br(x['disp'], 2):>7}%  mes {num_br(x['disp_mes'], 2):>7}%  "
                   f"quedas {x['quedas']}  fora {x['fora'] or '-'}  {'ABAIXO DA META' if x in abaixo else ''}")
    txt += ["", "Fora agora: " + (", ".join(x["nome"] for x in fora) if fora else "nenhuma"),
            f"Painel: {cfg.link_painel}", f"-- Monitor de Filiais v{VERSAO}"]

    def cel(v, meta_cor=True):
        if v is None:
            return '<td style="padding:6px 10px;color:#888">-</td>'
        cor = "#E31E24" if meta_cor and v < cfg.meta else "#00558C"
        return f'<td style="padding:6px 10px;text-align:right;color:{cor};font-weight:600">{num_br(v, 2)}%</td>'
    corpo = "".join(
        f'<tr style="border-bottom:1px solid #e5e7eb"><td style="padding:6px 10px">{html.escape(x["nome"])}</td>'
        f'<td style="padding:6px 10px;color:#555">{html.escape(x["operadora"] or "")}</td>'
        f'{cel(x["disp"])}{cel(x["disp_mes"])}<td style="padding:6px 10px;text-align:right">{x["quedas"] or ""}</td>'
        f'<td style="padding:6px 10px">{x["fora"]}</td>'
        f'<td style="padding:6px 10px;text-align:right">{num_br(x["ms"])}</td>'
        f'<td style="padding:6px 10px">{"<b style=color:#E31E24>FORA</b>" if x["status"] == "FORA" else ""}</td></tr>'
        for x in linhas)
    html_corpo = f"""<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#1d2330">
<div style="background:#00558C;color:#fff;padding:14px 18px;font-size:18px;font-weight:600">Monitor de Filiais - resumo de {dia_br}</div>
<p style="margin:14px 0">Meta de disponibilidade: <b>{num_br(cfg.meta, 1)}%</b>.
{f'<b style="color:#E31E24">{len(abaixo)} filial(is) abaixo da meta.</b>' if abaixo else 'Todas as filiais dentro da meta.'}
{f' <b style="color:#E31E24">Fora agora: {html.escape(", ".join(x["nome"] for x in fora))}.</b>' if fora else ''}</p>
<table style="border-collapse:collapse;font-size:13px"><tr style="background:#f1f5f9;text-align:left">
<th style="padding:6px 10px">Filial</th><th style="padding:6px 10px">Operadora</th><th style="padding:6px 10px">Dia</th>
<th style="padding:6px 10px">Mes ate o dia</th><th style="padding:6px 10px">Quedas</th><th style="padding:6px 10px">Tempo fora</th>
<th style="padding:6px 10px">Latencia ms</th><th style="padding:6px 10px"></th></tr>{corpo}</table>
<p style="margin-top:14px"><a href="{html.escape(cfg.link_painel)}" style="color:#00558C">Abrir o painel</a></p>
<p style="color:#888;font-size:12px">Monitor de Filiais v{VERSAO}</p></div>"""
    return assunto, "\n".join(txt), html_corpo


# ---------------------------------------------------------------- web
class App:
    def __init__(self, cfg, db, monitor):
        self.cfg, self.db, self.monitor = cfg, db, monitor
        self.servidor = None


def validar_filial(dados, parcial=False):
    f = {k: str(dados.get(k, "")).strip()[:200] for k in CAMPOS_FILIAL if k in dados or not parcial}
    if "endereco" in f and not RE_ENDERECO.match(f["endereco"]):
        raise ValueError("Endereco invalido. Use IP (10.0.0.1) ou nome (roteador.filial.local).")
    if "nome" in f and not f["nome"]:
        raise ValueError("Informe o nome da filial.")
    return f


def criar_handler(app: App):
    pagina = PASTA_PROGRAMA / "painel.html"
    exige_senha = bool(app.cfg.web_usuario or app.cfg.web_senha)
    esperado = base64.b64encode(f"{app.cfg.web_usuario}:{app.cfg.web_senha}".encode()).decode()

    class H(BaseHTTPRequestHandler):
        server_version = f"MonitorFiliais/{VERSAO}"

        def log_message(self, fmt, *args):
            log.debug("web: " + fmt, *args)

        def _resp(self, codigo, corpo: bytes, tipo="application/json; charset=utf-8", extra=None):
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(corpo)

        def _json(self, obj, codigo=200):
            self._resp(codigo, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def _autorizado(self):
            if not exige_senha:
                return True
            a = self.headers.get("Authorization", "")
            if a.startswith("Basic ") and hmac.compare_digest(a[6:].strip(), esperado):
                return True
            self._resp(401, b'{"erro":"senha"}', extra={"WWW-Authenticate": 'Basic realm="Monitor de Filiais"'})
            return False

        def _corpo(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(min(n, 65536)).decode("utf-8")) if n else {}

        def _horas(self, qs):
            try:
                return min(24 * 31, max(1.0, float(qs.get("horas", ["24"])[0])))
            except ValueError:
                return 24.0

        def _id(self, s):
            return int(s) if s.isdigit() else -1

        def do_GET(self):
            if not self._autorizado():
                return
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            partes = [p for p in u.path.split("/") if p]
            if u.path == "/":
                self._resp(200, pagina.read_bytes(), "text/html; charset=utf-8")
            elif partes == ["api", "geral"]:
                d = dados_geral(app.db, app.cfg, ler_mes(qs))
                d.update(versao=VERSAO, meta=app.cfg.meta, intervalo=app.cfg.intervalo,
                         pings_por_rodada=app.cfg.pings_por_rodada, falhas_para_alerta=app.cfg.falhas_para_alerta,
                         email_ativo=app.cfg.email_ativo, resumo_ativo=app.cfg.resumo_ativo,
                         resumo_hora="%02d:%02d" % app.cfg.resumo_hora,
                         resumo_resultado=app.db.get_estado("resumo_resultado"),
                         ultima_rodada=app.monitor.ultima_rodada)
                self._json(d)
            elif len(partes) == 3 and partes[:2] == ["api", "filial"]:
                d = dados_filial(app.db, app.cfg, self._id(partes[2]), self._horas(qs), ler_mes(qs))
                if d is None:
                    return self._json({"erro": "filial nao encontrada"}, 404)
                d["meta"] = app.cfg.meta
                d["intervalo"] = app.cfg.intervalo
                self._json(d)
            elif partes == ["api", "relatorio"]:
                d = dados_relatorio(app.db, app.cfg, ler_mes(qs))
                d["meta"] = app.cfg.meta
                self._json(d)
            elif u.path == "/relatorio.csv":
                mes = ler_mes(qs)
                self._resp(200, csv_relatorio(dados_relatorio(app.db, app.cfg, mes), app.cfg.meta),
                           "text/csv; charset=utf-8",
                           {"Content-Disposition": f'attachment; filename="disponibilidade_filiais_{mes}.csv"'})
            else:
                self._json({"erro": "nao encontrado"}, 404)

        def do_POST(self):
            if not self._autorizado():
                return
            partes = [p for p in urlparse(self.path).path.split("/") if p]
            try:
                dados = self._corpo()
            except (ValueError, UnicodeDecodeError):
                return self._json({"erro": "JSON invalido"}, 400)
            try:
                if partes == ["api", "filiais"]:
                    f = validar_filial(dados)
                    try:
                        hid = app.db.x(f"INSERT INTO hosts ({','.join(f)}, criado_em) VALUES "
                                       f"({','.join('?' * len(f))}, ?)", (*f.values(), agora()))
                    except sqlite3.IntegrityError:
                        return self._json({"erro": f"{f['endereco']} ja esta cadastrado."}, 409)
                    log.info("Cadastrada: %s (%s)", f["nome"], f["endereco"])
                    app.monitor.acordar.set()
                    return self._json({"id": hid})
                if len(partes) == 3 and partes[:2] == ["api", "filiais"]:
                    hid = self._id(partes[2])
                    if not app.db.q("SELECT 1 FROM hosts WHERE id=?", (hid,)):
                        return self._json({"erro": "filial nao encontrada"}, 404)
                    f = validar_filial(dados, parcial=True)
                    if f:
                        try:
                            app.db.x(f"UPDATE hosts SET {', '.join(k + '=?' for k in f)} WHERE id=?",
                                     (*f.values(), hid))
                        except sqlite3.IntegrityError:
                            return self._json({"erro": f"{f.get('endereco')} ja esta cadastrado."}, 409)
                    return self._json({"ok": True})
                if len(partes) == 4 and partes[:2] == ["api", "filiais"] and partes[3] == "pausar":
                    hid = self._id(partes[2])
                    h = app.db.q("SELECT * FROM hosts WHERE id=?", (hid,))
                    if not h:
                        return self._json({"erro": "filial nao encontrada"}, 404)
                    novo = 0 if h[0]["ativo"] else 1
                    app.db.x("UPDATE hosts SET ativo=?, status='NOVO', falhas=0, primeira_falha=NULL WHERE id=?",
                             (novo, hid))
                    log.info("%s: %s", "Reativada" if novo else "Pausada", h[0]["endereco"])
                    if novo:
                        app.monitor.acordar.set()
                    return self._json({"ok": True})
            except ValueError as ex:
                return self._json({"erro": str(ex)}, 400)
            if partes == ["api", "teste-email"]:
                ok, det = enviar_email(app.cfg, "[Monitor Filiais] E-mail de teste",
                                       f"Teste enviado em {agora()}.\nSe chegou, os alertas vao chegar.\n"
                                       f"Painel: {app.cfg.link_painel}", tentativas=1)
                return self._json({"ok": ok, "detalhe": det})
            if partes == ["api", "resumo"]:
                ok, det = app.monitor.resumo_diario(forcar=True)
                return self._json({"ok": ok, "detalhe": det})
            if partes == ["api", "encerrar"]:
                self._json({"ok": True})
                log.info("Encerrado pelo painel")
                threading.Thread(target=app.servidor.shutdown, daemon=True).start()
                return
            self._json({"erro": "nao encontrado"}, 404)

        def do_DELETE(self):
            if not self._autorizado():
                return
            partes = [p for p in urlparse(self.path).path.split("/") if p]
            if len(partes) == 3 and partes[:2] == ["api", "filiais"] and partes[2].isdigit():
                hid = int(partes[2])
                h = app.db.q("SELECT endereco FROM hosts WHERE id=?", (hid,))
                for t in ("pings", "eventos", "diario"):
                    app.db.x(f"DELETE FROM {t} WHERE host_id=?", (hid,))
                app.db.x("DELETE FROM hosts WHERE id=?", (hid,))
                if h:
                    log.info("Removida: %s", h[0]["endereco"])
                return self._json({"ok": True})
            self._json({"erro": "nao encontrado"}, 404)

    return H


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=f"Monitor de Filiais v{VERSAO}")
    ap.add_argument("--pasta", help="pasta do config.ini, banco e log (padrao: a pasta do programa)")
    ap.add_argument("--sem-navegador", action="store_true", help="nao abre o painel no navegador")
    ap.add_argument("--teste-email", action="store_true", help="manda um e-mail de teste e sai")
    ap.add_argument("--info", action="store_true", help="mostra porta/endereco do config em JSON e sai")
    args = ap.parse_args()

    pasta = Path(args.pasta) if args.pasta else PASTA_PROGRAMA
    pasta.mkdir(parents=True, exist_ok=True)

    log.setLevel(logging.INFO)
    fh = RotatingFileHandler(pasta / "monitor.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(fh)
    if sys.stdout is not None:  # pythonw / tarefa agendada nao tem console
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(sh)

    try:
        cfg = Config(pasta / "config.ini")
    except Exception as ex:
        log.error("config.ini com erro: %s", ex)
        sys.exit(2)
    url = f"http://localhost:{cfg.web_porta}"

    if args.info:  # usado pelo instalar_servidor.ps1
        print(json.dumps(dict(porta=cfg.web_porta, endereco=cfg.web_endereco, link=cfg.link_painel,
                              senha=bool(cfg.web_usuario or cfg.web_senha), email=cfg.email_ativo)))
        return

    if args.teste_email:
        ok, det = enviar_email(cfg, "[Monitor Filiais] E-mail de teste", f"Teste enviado em {agora()}.", tentativas=1)
        print(det)
        sys.exit(0 if ok else 1)

    # sem SO_REUSEADDR: no Windows ele deixaria um segundo monitor abrir a mesma porta
    ThreadingHTTPServer.allow_reuse_address = False
    try:
        servidor = ThreadingHTTPServer((cfg.web_endereco, cfg.web_porta), None)
    except OSError:
        log.info("Ja existe um monitor rodando na porta %s; abrindo o painel.", cfg.web_porta)
        if not args.sem_navegador:
            webbrowser.open(url)
        return

    db = Banco(pasta / "monitor.db")
    monitor = Monitor(cfg, db)
    app = App(cfg, db, monitor)
    app.servidor = servidor
    servidor.RequestHandlerClass = criar_handler(app)
    log.info("Monitor de Filiais v%s iniciado. Painel: %s (pasta %s)", VERSAO, cfg.link_painel, pasta)
    if cfg.web_endereco != "127.0.0.1" and not (cfg.web_usuario or cfg.web_senha):
        log.warning("Painel aberto para a rede SEM senha ([web] usuario/senha no config.ini)")
    monitor.start()
    if not args.sem_navegador:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    monitor.parar.set()
    monitor.acordar.set()
    log.info("Monitor encerrado.")


if __name__ == "__main__":
    main()
