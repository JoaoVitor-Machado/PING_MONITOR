"""
Monitor de Filiais v3.0 (06/11/2026)

Monitora as filiais por ping. Cada filial tem varios dispositivos (roteador
principal, impressora, PC, camera...). A cada 30 segundos manda 5 pings para
cada dispositivo e guarda latencia, perda de pacotes e jitter em SQLite.
O painel (http://<servidor>:8765) mostra visao geral, pagina da filial com
graficos por dispositivo (de 1 hora a 30 dias, com zoom), calendario de
disponibilidade e relatorio mensal, e toca um ALARME SONORO no navegador
quando um dispositivo marcado fica sem responder.

A disponibilidade da filial (calendario, relatorio, meta) e a do roteador
principal. So usa a biblioteca padrao do Python (3.10+). Windows.

v3.0 (06/11/2026): filial com varios dispositivos (tipo, principal, alarme);
     cadastro em lote; alarme sonoro no painel no lugar do e-mail (e-mail e
     resumo diario removidos); ping a cada 30 s; detalhe dos pings guardado
     30 dias; graficos de 1 h a 30 dias com intervalo livre e zoom; tema
     escuro; relatorio mais simples.
v2.0 (05/11/2026): filiais, perda/jitter, calendario, relatorio, senha.
v1.0 (05/11/2026): primeira versao.

Uso:
    pythonw monitor_ping.py                 (segundo plano, abre o navegador)
    python  monitor_ping.py --sem-navegador (com console, para ver o log)
"""
VERSAO = "3.1"

import argparse
import base64
import configparser
import csv
import hmac
import io
import json
import logging
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("monitor")
PASTA_PROGRAMA = Path(__file__).resolve().parent

CONFIG_PADRAO = """\
[monitor]
# segundos entre uma rodada de ping e a proxima
intervalo = 30
# pings enviados por rodada para cada dispositivo (mede perda e jitter)
pings_por_rodada = 5
# rodadas seguidas sem nenhuma resposta para considerar o dispositivo FORA (e tocar o alarme)
falhas_para_alerta = 3
# tempo maximo de espera de cada ping, em milissegundos
timeout_ms = 1000
# meta de disponibilidade em % (colore o calendario e o relatorio)
meta_disponibilidade = 97
# dias de detalhe de cada ping (graficos); o resumo por dia (calendario/relatorio) fica para sempre
dias_historico = 30

[web]
# 127.0.0.1 = so esta maquina abre o painel; 0.0.0.0 = qualquer maquina da rede (servidor)
endereco = 127.0.0.1
porta = 8765
# usuario e senha do painel; em branco = sem senha
usuario =
senha =
"""

RE_TEMPO = re.compile(r"(?:tempo|time)\s*[=<]\s*(\d+)\s*ms", re.I)
RE_ENDERECO = re.compile(r"^[A-Za-z0-9:][A-Za-z0-9.\-:%]{0,252}$")  # nunca comecar com '-' (viraria opcao do ping)
CREATE_NO_WINDOW = 0x08000000
FMT = "%Y-%m-%d %H:%M:%S"
CAMPOS_FILIAL = ("nome", "operadora", "circuito", "velocidade", "contato", "obs")
TIPO_PRINCIPAL = "Roteador principal"
BALDES = (30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400, 21600, 43200)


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


def disp(rodadas, ok):
    return round(100.0 * (ok or 0) / rodadas, 2) if rodadas else None


# ---------------------------------------------------------------- config
class Config:
    def __init__(self, arq: Path):
        if not arq.exists():
            arq.write_text(CONFIG_PADRAO, encoding="utf-8")
        cp = configparser.ConfigParser(interpolation=None)
        cp.read_string(CONFIG_PADRAO)  # padroes; o arquivo sobrescreve
        cp.read(arq, encoding="utf-8")
        m, w = cp["monitor"], cp["web"]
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
                CREATE TABLE IF NOT EXISTS filiais (
                    id INTEGER PRIMARY KEY,
                    nome TEXT NOT NULL,
                    operadora TEXT NOT NULL DEFAULT '',
                    circuito TEXT NOT NULL DEFAULT '',
                    velocidade TEXT NOT NULL DEFAULT '',
                    contato TEXT NOT NULL DEFAULT '',
                    obs TEXT NOT NULL DEFAULT '',
                    criado_em TEXT NOT NULL
                );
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
            # migracoes v1 -> v2 -> v3: colunas novas
            col_h = {r[1] for r in self.con.execute("PRAGMA table_info(hosts)")}
            for c, t in (("operadora", "TEXT NOT NULL DEFAULT ''"), ("circuito", "TEXT NOT NULL DEFAULT ''"),
                         ("velocidade", "TEXT NOT NULL DEFAULT ''"), ("contato", "TEXT NOT NULL DEFAULT ''"),
                         ("obs", "TEXT NOT NULL DEFAULT ''"), ("filial_id", "INTEGER"),
                         ("tipo", "TEXT NOT NULL DEFAULT ''"), ("principal", "INTEGER NOT NULL DEFAULT 0"),
                         ("alarme", "INTEGER NOT NULL DEFAULT 0"), ("ultimo_perda", "REAL"),
                         ("ultimo_jitter", "REAL")):
                if c not in col_h:
                    self.con.execute(f"ALTER TABLE hosts ADD COLUMN {c} {t}")
            self.con.execute("CREATE INDEX IF NOT EXISTS ix_hosts_filial ON hosts(filial_id)")
            col_p = {r[1] for r in self.con.execute("PRAGMA table_info(pings)")}
            for c, t in (("enviados", "INTEGER"), ("recebidos", "INTEGER"), ("perda", "REAL"), ("jitter", "REAL")):
                if c not in col_p:
                    self.con.execute(f"ALTER TABLE pings ADD COLUMN {c} {t}")
            self.con.execute("UPDATE pings SET enviados=1, recebidos=ok, perda=CASE WHEN ok=1 THEN 0 ELSE 100 END "
                             "WHERE enviados IS NULL")
            # v3 -> v3.1: localizacao da filial (CEP, endereco, coordenadas para o mapa)
            col_f = {r[1] for r in self.con.execute("PRAGMA table_info(filiais)")}
            for c, t in (("cep", "TEXT NOT NULL DEFAULT ''"), ("local", "TEXT NOT NULL DEFAULT ''"),
                         ("lat", "REAL"), ("lon", "REAL")):
                if c not in col_f:
                    self.con.execute(f"ALTER TABLE filiais ADD COLUMN {c} {t}")
            # v2 -> v3: cada host antigo vira uma filial com o roteador principal
            antigos = self.con.execute("SELECT * FROM hosts WHERE filial_id IS NULL").fetchall()
            for h in antigos:
                cur = self.con.execute(
                    "INSERT INTO filiais (nome, operadora, circuito, velocidade, contato, obs, criado_em) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (h["nome"] or h["endereco"], h["operadora"], h["circuito"], h["velocidade"], h["contato"],
                     h["obs"], h["criado_em"]))
                ult = self.con.execute("SELECT perda, jitter FROM pings WHERE host_id=? ORDER BY ts DESC LIMIT 1",
                                       (h["id"],)).fetchone()
                self.con.execute("UPDATE hosts SET filial_id=?, tipo=?, principal=1, alarme=1, nome='', "
                                 "ultimo_perda=?, ultimo_jitter=? WHERE id=?",
                                 (cur.lastrowid, TIPO_PRINCIPAL, ult["perda"] if ult else None,
                                  ult["jitter"] if ult else None, h["id"]))
            if antigos:
                log.info("Migracao v3: %d host(s) antigo(s) viraram filial com roteador principal", len(antigos))

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with self.lock:
            return self.con.execute(sql, args).lastrowid

    def agregar_dia(self, dia: str, intervalo: int):
        """Recalcula o resumo do dia (todos os dispositivos) a partir dos pings."""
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


# ---------------------------------------------------------------- monitor
class Monitor(threading.Thread):
    def __init__(self, cfg: Config, db: Banco):
        super().__init__(daemon=True, name="monitor")
        self.cfg, self.db = cfg, db
        self.parar = threading.Event()
        self.acordar = threading.Event()
        self.ultima_rodada = None
        self.duracao_rodada = None
        self.ultima_limpeza = 0.0
        self.dia_atual = date.today().isoformat()

    def run(self):
        log.info("Monitor iniciado: intervalo %ss, %d pings por rodada, alarme com %d rodadas sem resposta",
                 self.cfg.intervalo, self.cfg.pings_por_rodada, self.cfg.falhas_para_alerta)
        self.recalcular_diario()
        while not self.parar.is_set():
            inicio = time.monotonic()
            try:
                self.rodada()
                self.virada_de_dia()
                self.limpar_historico()
            except Exception:
                log.exception("Erro na rodada de ping")
            self.duracao_rodada = round(time.monotonic() - inicio, 1)
            if self.duracao_rodada > self.cfg.intervalo:
                log.warning("Rodada levou %.0fs, mais que o intervalo de %ss", self.duracao_rodada, self.cfg.intervalo)
            espera = max(1.0, self.cfg.intervalo - (time.monotonic() - inicio))
            self.acordar.wait(espera)
            self.acordar.clear()

    def recalcular_diario(self):
        dias = [r["d"] for r in self.db.q("SELECT DISTINCT substr(ts,1,10) d FROM pings")]
        for d in dias:
            self.db.agregar_dia(d, self.cfg.intervalo)
        if dias:
            log.info("Resumo diario recalculado: %d dia(s)", len(dias))

    def virada_de_dia(self):
        hoje = date.today().isoformat()
        if hoje != self.dia_atual:
            self.db.agregar_dia(self.dia_atual, self.cfg.intervalo)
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
            with ThreadPoolExecutor(max_workers=min(64, len(hosts))) as ex:
                resultados = list(ex.map(
                    lambda h: pingar(h["endereco"], self.cfg.pings_por_rodada, self.cfg.timeout_ms), hosts))
            ts = agora()
            for h, r in zip(hosts, resultados):
                self.registrar(h, r, ts)
            self.db.agregar_dia(ts[:10], self.cfg.intervalo)
        self.ultima_rodada = agora()

    def registrar(self, h, r, ts):
        atual = self.db.q("SELECT * FROM hosts WHERE id = ?", (h["id"],))
        if not atual or not atual[0]["ativo"]:
            return  # removido/pausado durante a rodada
        h = atual[0]
        ok = r["recebidos"] > 0
        self.db.x("INSERT INTO pings (host_id, ts, ok, ms, enviados, recebidos, perda, jitter) "
                  "VALUES (?,?,?,?,?,?,?,?)",
                  (h["id"], ts, int(ok), r["ms"], r["enviados"], r["recebidos"], r["perda"], r["jitter"]))
        status_ant = h["status"]
        if ok:
            falhas, primeira, status = 0, None, "OK"
            if status_ant == "FORA":
                ini = datetime.strptime(h["primeira_falha"], FMT)
                dur = int((datetime.strptime(ts, FMT) - ini).total_seconds())
                self.db.x("INSERT INTO eventos (host_id, ts, tipo, duracao_s) VALUES (?,?,?,?)",
                          (h["id"], ts, "VOLTOU", dur))
                log.warning("VOLTOU: %s (%s) depois de %s", h["tipo"] or h["nome"], h["endereco"], fmt_duracao(dur))
        else:
            falhas = h["falhas"] + 1
            primeira = h["primeira_falha"] if h["falhas"] else ts
            if status_ant == "FORA":
                status = "FORA"
            elif falhas >= self.cfg.falhas_para_alerta:
                status = "FORA"
                self.db.x("INSERT INTO eventos (host_id, ts, tipo) VALUES (?,?,?)", (h["id"], ts, "CAIU"))
                log.warning("CAIU: %s (%s)", h["tipo"] or h["nome"], h["endereco"])
            else:
                status = "FALHANDO"
        self.db.x("UPDATE hosts SET status=?, falhas=?, primeira_falha=?, ultimo_ping=?, ultimo_ms=?, "
                  "ultimo_perda=?, ultimo_jitter=? WHERE id=?",
                  (status, falhas, primeira, ts, r["ms"], r["perda"], r["jitter"], h["id"]))


# ---------------------------------------------------------------- consultas
def resumo_periodo(db: Banco, dia_ini: str, dia_fim: str):
    """Disponibilidade e medias por dispositivo entre dia_ini e dia_fim (inclusive), pelo resumo diario."""
    linhas = db.q(
        "SELECT host_id, SUM(rodadas) rod, SUM(rodadas_ok) ok, SUM(quedas) quedas, SUM(fora_s) fora_s, "
        "SUM(ms_media*rodadas_ok)/NULLIF(SUM(CASE WHEN ms_media IS NOT NULL THEN rodadas_ok END),0) ms, "
        "SUM(perda_media*rodadas)/SUM(rodadas) perda "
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
    return m if re.fullmatch(r"\d{4}-\d{2}", m) else date.today().strftime("%Y-%m")


def dispositivo_publico(h):
    return dict(id=h["id"], filial_id=h["filial_id"], tipo=h["tipo"], nome=h["nome"], endereco=h["endereco"],
                principal=bool(h["principal"]), alarme=bool(h["alarme"]), ativo=bool(h["ativo"]),
                status=h["status"] if h["ativo"] else "PAUSADO", falhas=h["falhas"],
                fora_desde=h["primeira_falha"] if h["status"] == "FORA" and h["ativo"] else None,
                ultimo_ping=h["ultimo_ping"], ultimo_ms=h["ultimo_ms"], perda=h["ultimo_perda"],
                jitter=h["ultimo_jitter"])


def carregar_filiais(db: Banco):
    filiais = db.q("SELECT * FROM filiais ORDER BY nome COLLATE NOCASE")
    hosts = db.q("SELECT * FROM hosts ORDER BY principal DESC, tipo COLLATE NOCASE, nome COLLATE NOCASE, endereco")
    por_filial = {}
    for h in hosts:
        por_filial.setdefault(h["filial_id"], []).append(dispositivo_publico(h))
    for f in filiais:
        f["dispositivos"] = por_filial.get(f["id"], [])
        f["principal"] = next((d for d in f["dispositivos"] if d["principal"]), None)
        p = f["principal"]
        f["status"] = p["status"] if p else "SEM ROTEADOR"
    return filiais


def calcular_alarmes(filiais):
    """Dispositivos FORA com alarme ligado. Se o roteador principal da filial
    esta FORA, os outros dispositivos dela nao geram alarme separado."""
    alarmes = []
    for f in filiais:
        p = f["principal"]
        principal_fora = p is not None and p["status"] == "FORA"
        for d in f["dispositivos"]:
            if d["status"] != "FORA" or not d["alarme"]:
                continue
            if principal_fora and not d["principal"]:
                continue
            outros = sum(1 for x in f["dispositivos"] if x["id"] != d["id"] and x["status"] in ("FORA", "FALHANDO")) \
                if d["principal"] else 0
            alarmes.append(dict(chave=f"{d['id']}|{d['fora_desde']}", host_id=d["id"], filial_id=f["id"],
                                filial=f["nome"], tipo=d["tipo"], nome=d["nome"], endereco=d["endereco"],
                                fora_desde=d["fora_desde"], principal=d["principal"], outros_sem_resposta=outros))
    return alarmes


def dados_status(db: Banco, monitor):
    filiais = carregar_filiais(db)
    return dict(alarmes=calcular_alarmes(filiais), ultima_rodada=monitor.ultima_rodada,
                fora=sum(1 for f in filiais for d in f["dispositivos"] if d["status"] == "FORA"),
                agora=agora())


def dados_geral(db: Banco, cfg: Config, mes: str):
    hoje = date.today()
    filiais = carregar_filiais(db)
    r_hoje = resumo_periodo(db, hoje.isoformat(), hoje.isoformat())
    r_7 = resumo_periodo(db, (hoje - timedelta(days=6)).isoformat(), hoje.isoformat())
    r_30 = resumo_periodo(db, (hoje - timedelta(days=29)).isoformat(), hoje.isoformat())
    ini, fim = mes_limites(mes)
    r_mes = resumo_periodo(db, ini.isoformat(), fim.isoformat())
    cal_ini = min(ini, hoje - timedelta(days=29)).isoformat()
    cal = {}
    for r in db.q("SELECT d.host_id, d.dia, d.rodadas, d.rodadas_ok, d.quedas FROM diario d "
                  "JOIN hosts h ON h.id=d.host_id AND h.principal=1 WHERE d.dia >= ? AND d.dia <= ?",
                  (cal_ini, max(fim, hoje).isoformat())):
        cal.setdefault(r["host_id"], {})[r["dia"]] = dict(d=disp(r["rodadas"], r["rodadas_ok"]), q=r["quedas"])
    ult30 = [(hoje - timedelta(days=i)).isoformat() for i in range(29, -1, -1)]
    for f in filiais:
        p = f["principal"]
        pid = p["id"] if p else None
        for nome, r in (("hoje", r_hoje), ("d7", r_7), ("d30", r_30), ("mes", r_mes)):
            x = r.get(pid)
            f["disp_" + nome] = disp(x["rod"], x["ok"]) if x else None
        f["quedas_30"] = (r_30.get(pid) or {}).get("quedas") or 0
        c = cal.get(pid, {})
        f["calendario"] = {k: v for k, v in c.items() if ini.isoformat() <= k <= fim.isoformat()}
        f["ult30"] = [dict(dia=d, d=(c.get(d) or {}).get("d")) for d in ult30]
        f["qtd_ok"] = sum(1 for d in f["dispositivos"] if d["status"] == "OK")
        f["qtd_ativos"] = sum(1 for d in f["dispositivos"] if d["ativo"])
    eventos = db.q("SELECT e.ts, e.tipo, e.duracao_s, h.id host_id, h.tipo dtipo, h.nome dnome, h.endereco, "
                   "h.principal, f.id filial_id, f.nome filial FROM eventos e JOIN hosts h ON h.id=e.host_id "
                   "LEFT JOIN filiais f ON f.id=h.filial_id ORDER BY e.ts DESC, e.id DESC LIMIT 40")
    for e in eventos:
        e["duracao"] = fmt_duracao(e["duracao_s"])
    return dict(filiais=filiais, eventos=eventos, mes=mes, dias_mes=fim.day, hoje=hoje.isoformat())


def dados_filial(db: Banco, fid: int, mes: str):
    filiais = [f for f in carregar_filiais(db) if f["id"] == fid]
    if not filiais:
        return None
    f = filiais[0]
    desde = (datetime.now() - timedelta(hours=24)).strftime(FMT)
    ids = [d["id"] for d in f["dispositivos"]]
    if ids:
        marc = ",".join("?" * len(ids))
        d24 = {r["host_id"]: r for r in db.q(
            f"SELECT host_id, COUNT(*) rod, SUM(ok) ok, AVG(CASE WHEN ok=1 THEN ms END) ms FROM pings "
            f"WHERE ts >= ? AND host_id IN ({marc}) GROUP BY host_id", (desde, *ids))}
        for d in f["dispositivos"]:
            x = d24.get(d["id"])
            d["disp_24h"] = disp(x["rod"], x["ok"]) if x else None
            d["ms_24h"] = x["ms"] if x else None
    ini, fim = mes_limites(mes)
    p = f["principal"]
    dias = []
    if p:
        dias = db.q("SELECT * FROM diario WHERE host_id=? AND dia >= ? AND dia <= ? ORDER BY dia",
                    (p["id"], ini.isoformat(), fim.isoformat()))
        for d in dias:
            d["disp"] = disp(d["rodadas"], d["rodadas_ok"])
            d["fora"] = fmt_duracao(d["fora_s"])
    r_mes = resumo_periodo(db, ini.isoformat(), fim.isoformat()).get(p["id"]) if p else None
    eventos = []
    if ids:
        eventos = db.q(f"SELECT e.ts, e.tipo, e.duracao_s, h.id host_id, h.tipo dtipo, h.nome dnome, h.endereco, "
                       f"h.principal FROM eventos e JOIN hosts h ON h.id=e.host_id WHERE e.host_id IN ({marc}) "
                       f"AND e.ts >= ? ORDER BY e.ts DESC, e.id DESC LIMIT 300",
                       (*ids, (date.today() - timedelta(days=90)).isoformat()))
        for e in eventos:
            e["duracao"] = fmt_duracao(e["duracao_s"])
    return dict(filial=f, dias=dias, mes=mes, dias_mes=fim.day, eventos=eventos, hoje=date.today().isoformat(),
                disp_mes=disp(r_mes["rod"], r_mes["ok"]) if r_mes else None)


def ler_data(s):
    s = (s or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    return None


def dados_serie(db: Banco, cfg: Config, hid: int, qs):
    h = db.q("SELECT * FROM hosts WHERE id=?", (hid,))
    if not h:
        return None
    de, ate = ler_data((qs.get("de") or [""])[0]), ler_data((qs.get("ate") or [""])[0])
    if not (de and ate and ate > de):
        try:
            horas = min(24 * 31, max(0.25, float((qs.get("horas") or ["24"])[0])))
        except ValueError:
            horas = 24.0
        ate = datetime.now()
        de = ate - timedelta(hours=horas)
    if (ate - de).days > 31:
        de = ate - timedelta(days=31)
    segundos = (ate - de).total_seconds()
    alvo = max(cfg.intervalo, segundos / 240)
    balde = next((b for b in BALDES if b >= alvo), BALDES[-1])
    serie = db.q(
        "SELECT datetime((CAST(strftime('%s', ts) AS INTEGER) / ?) * ?, 'unixepoch') t, COUNT(*) n, SUM(ok) ok, "
        "AVG(CASE WHEN ok=1 THEN ms END) ms, MIN(CASE WHEN ok=1 THEN ms END) ms_min, "
        "MAX(CASE WHEN ok=1 THEN ms END) ms_max, AVG(perda) perda, AVG(CASE WHEN ok=1 THEN jitter END) jitter "
        "FROM pings WHERE host_id=? AND ts >= ? AND ts <= ? GROUP BY 1 ORDER BY 1",
        (balde, balde, hid, de.strftime(FMT), ate.strftime(FMT)))
    for s in serie:
        s["disp"] = disp(s["n"], s["ok"])
    r = db.q("SELECT COUNT(*) rod, SUM(ok) ok, AVG(CASE WHEN ok=1 THEN ms END) ms, "
             "MAX(CASE WHEN ok=1 THEN ms END) ms_max, AVG(perda) perda, AVG(CASE WHEN ok=1 THEN jitter END) jitter "
             "FROM pings WHERE host_id=? AND ts >= ? AND ts <= ?", (hid, de.strftime(FMT), ate.strftime(FMT)))[0]
    return dict(host=dispositivo_publico(h[0]), serie=serie, balde=balde, de=de.strftime(FMT), ate=ate.strftime(FMT),
                periodo=dict(disp=disp(r["rod"], r["ok"]), ms=r["ms"], ms_max=r["ms_max"], perda=r["perda"],
                             jitter=r["jitter"], rodadas=r["rod"]))


def dados_relatorio(db: Banco, cfg: Config, mes: str):
    ini, fim = mes_limites(mes)
    ant = mes_anterior(mes)
    aini, afim = mes_limites(ant)
    atual = resumo_periodo(db, ini.isoformat(), fim.isoformat())
    anterior = resumo_periodo(db, aini.isoformat(), afim.isoformat())
    linhas, ops = [], {}
    for f in carregar_filiais(db):
        p = f["principal"]
        a = atual.get(p["id"]) if p else None
        b = anterior.get(p["id"]) if p else None
        da = disp(a["rod"], a["ok"]) if a else None
        db_ = disp(b["rod"], b["ok"]) if b else None
        linhas.append(dict(
            id=f["id"], nome=f["nome"], operadora=f["operadora"], disp=da, disp_ant=db_,
            var=round(da - db_, 2) if da is not None and db_ is not None else None,
            meta_ok=None if da is None else da >= cfg.meta, quedas=a["quedas"] if a else 0,
            fora_s=a["fora_s"] if a else 0, fora=fmt_duracao(a["fora_s"]) if a else "",
            ms=a["ms"] if a else None, perda=a["perda"] if a else None))
        if a:
            o = ops.setdefault(f["operadora"] or "(sem operadora)",
                               dict(operadora=f["operadora"] or "(sem operadora)", filiais=0, rod=0, ok=0,
                                    quedas=0, fora_s=0, abaixo=0))
            o["filiais"] += 1
            o["rod"] += a["rod"]
            o["ok"] += a["ok"]
            o["quedas"] += a["quedas"]
            o["fora_s"] += a["fora_s"]
            o["abaixo"] += 1 if da < cfg.meta else 0
    operadoras = []
    for o in sorted(ops.values(), key=lambda x: x["operadora"].lower()):
        o["disp"] = disp(o["rod"], o["ok"])
        o["fora"] = fmt_duracao(o["fora_s"])
        operadoras.append(o)
    medidas = [l for l in linhas if l["disp"] is not None]
    resumo = dict(
        filiais=len(medidas), na_meta=sum(1 for l in medidas if l["meta_ok"]),
        media=round(sum(l["disp"] for l in medidas) / len(medidas), 2) if medidas else None,
        quedas=sum(l["quedas"] for l in medidas), fora=fmt_duracao(sum(l["fora_s"] for l in medidas)))
    return dict(mes=mes, mes_ant=ant, filiais=linhas, operadoras=operadoras, resumo=resumo)


def csv_relatorio(rel, meta):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow([f"Disponibilidade das filiais - {rel['mes']} (meta {num_br(meta, 1)}%, base: roteador principal)"])
    w.writerow([])
    w.writerow(["Filial", "Operadora", "Disponibilidade %", f"{rel['mes_ant']} %", "Variacao (p.p.)", "Meta",
                "Quedas", "Tempo indisponivel", "Latencia media ms", "Perda media %"])
    for f in rel["filiais"]:
        w.writerow([f["nome"], f["operadora"], num_br(f["disp"], 2), num_br(f["disp_ant"], 2), num_br(f["var"], 2),
                    "" if f["meta_ok"] is None else ("atingida" if f["meta_ok"] else "ABAIXO"), f["quedas"],
                    f["fora"], num_br(f["ms"]), num_br(f["perda"], 2)])
    w.writerow([])
    w.writerow(["Operadora", "Filiais", "Disponibilidade %", "Filiais abaixo da meta", "Quedas", "Tempo indisponivel"])
    for o in rel["operadoras"]:
        w.writerow([o["operadora"], o["filiais"], num_br(o["disp"], 2), o["abaixo"], o["quedas"], o["fora"]])
    return ("﻿" + buf.getvalue()).encode("utf-8")


# ---------------------------------------------------------------- cadastro
def validar_filial(dados, parcial=False):
    f = {k: str(dados.get(k, "")).strip()[:200] for k in CAMPOS_FILIAL if k in dados or not parcial}
    if "nome" in f and not f["nome"]:
        raise ValueError("Informe o nome da filial.")
    f.update(validar_local(dados, parcial))
    return f


def validar_local(dados, parcial=False):
    """CEP (8 digitos ou vazio), endereco em texto e coordenadas (lat/lon ou vazio)."""
    f = {}
    if "cep" in dados or not parcial:
        cep = re.sub(r"\D", "", str(dados.get("cep") or ""))
        if cep and len(cep) != 8:
            raise ValueError("CEP invalido: use 8 numeros (ex. 89250-000).")
        f["cep"] = cep
    if "local" in dados or not parcial:
        f["local"] = str(dados.get("local") or "").strip()[:200]
    for k, lim in (("lat", 90), ("lon", 180)):
        if k in dados or not parcial:
            v = dados.get(k)
            if v in (None, ""):
                f[k] = None
                continue
            try:
                v = float(str(v).replace(",", "."))
            except ValueError:
                raise ValueError("Coordenada invalida: " + str(dados.get(k)))
            if not -lim <= v <= lim:
                raise ValueError("Coordenada fora do mapa: " + str(v))
            f[k] = round(v, 6)
    if ("lat" in f) != ("lon" in f) or (f.get("lat") is None) != (f.get("lon") is None):
        raise ValueError("Informe latitude e longitude juntas.")
    return f


def ler_matriz(db: Banco):
    r = db.q("SELECT valor FROM estado WHERE chave='matriz'")
    try:
        return json.loads(r[0]["valor"]) if r else None
    except ValueError:
        return None


def validar_dispositivo(dados, parcial=False):
    d = {}
    if "endereco" in dados or not parcial:
        d["endereco"] = str(dados.get("endereco", "")).strip()
        if not RE_ENDERECO.match(d["endereco"]):
            raise ValueError(f"Endereco invalido: '{d['endereco']}'. Use IP (10.0.0.1) ou nome (impressora.local).")
    if "tipo" in dados or not parcial:
        d["tipo"] = str(dados.get("tipo", "")).strip()[:60] or "Outro"
    if "nome" in dados or not parcial:
        d["nome"] = str(dados.get("nome", "")).strip()[:120]
    for k in ("principal", "alarme"):
        if k in dados or not parcial:
            d[k] = 1 if dados.get(k) in (True, 1, "1", "sim", "true", "on") else 0
    return d


def gravar_dispositivo(db: Banco, fid: int, d: dict, hid: int = None):
    """Insere ou altera. So um roteador principal por filial."""
    with db.lock:
        try:
            db.con.execute("BEGIN")
            if d.get("principal"):
                db.con.execute("UPDATE hosts SET principal=0 WHERE filial_id=? AND id<>?", (fid, hid or -1))
            if hid:
                db.con.execute(f"UPDATE hosts SET {', '.join(k + '=?' for k in d)} WHERE id=?", (*d.values(), hid))
            else:
                cur = db.con.execute(f"INSERT INTO hosts ({','.join(d)}, filial_id, criado_em) VALUES "
                                     f"({','.join('?' * len(d))}, ?, ?)", (*d.values(), fid, agora()))
                hid = cur.lastrowid
            db.con.execute("COMMIT")
        except Exception:
            db.con.execute("ROLLBACK")
            raise
    return hid


def ler_lote(texto: str):
    """Linhas 'IP;tipo;nome' (tambem aceita TAB ou virgula). '#' = comentario."""
    itens, erros = [], []
    for n, linha in enumerate(texto.splitlines(), 1):
        linha = linha.strip()
        if not linha or linha.startswith("#"):
            continue
        sep = ";" if ";" in linha else ("\t" if "\t" in linha else ",")
        partes = [p.strip() for p in linha.split(sep)]
        try:
            d = validar_dispositivo({"endereco": partes[0], "tipo": partes[1] if len(partes) > 1 else "",
                                     "nome": sep.join(partes[2:]) if len(partes) > 2 else ""})
            itens.append((n, d))
        except ValueError as ex:
            erros.append(dict(linha=n, erro=str(ex)))
    return itens, erros


# ---------------------------------------------------------------- web
class App:
    def __init__(self, cfg, db, monitor):
        self.cfg, self.db, self.monitor = cfg, db, monitor
        self.servidor = None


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
            return json.loads(self.rfile.read(min(n, 1_000_000)).decode("utf-8")) if n else {}

        @staticmethod
        def _id(s):
            return int(s) if s.isdigit() else -1

        def do_GET(self):
            if not self._autorizado():
                return
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            p = [x for x in u.path.split("/") if x]
            if u.path == "/":
                return self._resp(200, pagina.read_bytes(), "text/html; charset=utf-8")
            if p == ["api", "status"]:
                return self._json(dados_status(app.db, app.monitor))
            if p == ["api", "geral"]:
                d = dados_geral(app.db, app.cfg, ler_mes(qs))
                d.update(versao=VERSAO, meta=app.cfg.meta, intervalo=app.cfg.intervalo,
                         pings_por_rodada=app.cfg.pings_por_rodada, falhas_para_alerta=app.cfg.falhas_para_alerta,
                         dias_historico=app.cfg.dias_historico, ultima_rodada=app.monitor.ultima_rodada,
                         duracao_rodada=app.monitor.duracao_rodada, matriz=ler_matriz(app.db))
                return self._json(d)
            if len(p) == 3 and p[:2] == ["api", "filial"]:
                d = dados_filial(app.db, self._id(p[2]), ler_mes(qs))
                if d is None:
                    return self._json({"erro": "filial nao encontrada"}, 404)
                d.update(meta=app.cfg.meta, intervalo=app.cfg.intervalo)
                return self._json(d)
            if len(p) == 3 and p[:2] == ["api", "serie"]:
                d = dados_serie(app.db, app.cfg, self._id(p[2]), qs)
                if d is None:
                    return self._json({"erro": "dispositivo nao encontrado"}, 404)
                return self._json(d)
            if p == ["api", "relatorio"]:
                d = dados_relatorio(app.db, app.cfg, ler_mes(qs))
                d["meta"] = app.cfg.meta
                return self._json(d)
            if u.path == "/relatorio.csv":
                mes = ler_mes(qs)
                return self._resp(200, csv_relatorio(dados_relatorio(app.db, app.cfg, mes), app.cfg.meta),
                                  "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="disponibilidade_filiais_{mes}.csv"'})
            self._json({"erro": "nao encontrado"}, 404)

        def do_POST(self):
            if not self._autorizado():
                return
            p = [x for x in urlparse(self.path).path.split("/") if x]
            try:
                dados = self._corpo()
            except (ValueError, UnicodeDecodeError):
                return self._json({"erro": "JSON invalido"}, 400)
            try:
                # filiais
                if p == ["api", "filiais"]:
                    f = validar_filial(dados)
                    ip = str(dados.get("ip_principal", "")).strip()
                    disp_p = validar_dispositivo({"endereco": ip, "tipo": TIPO_PRINCIPAL, "principal": 1,
                                                  "alarme": 1}) if ip else None
                    if disp_p and app.db.q("SELECT 1 FROM hosts WHERE endereco=?", (ip,)):
                        return self._json({"erro": f"{ip} ja esta cadastrado."}, 409)
                    fid = app.db.x(f"INSERT INTO filiais ({','.join(f)}, criado_em) VALUES "
                                   f"({','.join('?' * len(f))}, ?)", (*f.values(), agora()))
                    if disp_p:
                        gravar_dispositivo(app.db, fid, disp_p)
                        app.monitor.acordar.set()
                    log.info("Filial cadastrada: %s", f["nome"])
                    return self._json({"id": fid})
                if len(p) == 3 and p[:2] == ["api", "filiais"]:
                    fid = self._id(p[2])
                    if not app.db.q("SELECT 1 FROM filiais WHERE id=?", (fid,)):
                        return self._json({"erro": "filial nao encontrada"}, 404)
                    f = validar_filial(dados, parcial=True)
                    if f:
                        app.db.x(f"UPDATE filiais SET {', '.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), fid))
                    return self._json({"ok": True})
                # localizacao da matriz (centro do mapa)
                if p == ["api", "matriz"]:
                    m = validar_local(dados)
                    m["nome"] = str(dados.get("nome") or "Matriz").strip()[:80] or "Matriz"
                    app.db.x("INSERT OR REPLACE INTO estado (chave, valor) VALUES ('matriz', ?)", (json.dumps(m),))
                    return self._json({"ok": True})
                # dispositivos
                if p == ["api", "dispositivos"]:
                    fid = int(dados.get("filial_id") or 0)
                    if not app.db.q("SELECT 1 FROM filiais WHERE id=?", (fid,)):
                        return self._json({"erro": "filial nao encontrada"}, 404)
                    d = validar_dispositivo(dados)
                    try:
                        hid = gravar_dispositivo(app.db, fid, d)
                    except sqlite3.IntegrityError:
                        return self._json({"erro": f"{d['endereco']} ja esta cadastrado."}, 409)
                    log.info("Dispositivo cadastrado: %s %s (%s)", d["tipo"], d["nome"], d["endereco"])
                    app.monitor.acordar.set()
                    return self._json({"id": hid})
                if p == ["api", "dispositivos", "lote"]:
                    fid = int(dados.get("filial_id") or 0)
                    if not app.db.q("SELECT 1 FROM filiais WHERE id=?", (fid,)):
                        return self._json({"erro": "filial nao encontrada"}, 404)
                    itens, erros = ler_lote(str(dados.get("texto", "")))
                    tem_principal = bool(app.db.q("SELECT 1 FROM hosts WHERE filial_id=? AND principal=1", (fid,)))
                    criados = 0
                    for n, d in itens:
                        if d["tipo"].lower() == TIPO_PRINCIPAL.lower() and not tem_principal:
                            d["principal"] = d["alarme"] = 1
                            tem_principal = True
                        try:
                            gravar_dispositivo(app.db, fid, d)
                            criados += 1
                        except sqlite3.IntegrityError:
                            erros.append(dict(linha=n, erro=f"{d['endereco']} ja esta cadastrado."))
                    log.info("Lote: %d dispositivo(s) cadastrado(s), %d erro(s)", criados, len(erros))
                    if criados:
                        app.monitor.acordar.set()
                    return self._json({"criados": criados, "erros": sorted(erros, key=lambda e: e["linha"])})
                if len(p) == 3 and p[:2] == ["api", "dispositivos"]:
                    hid = self._id(p[2])
                    h = app.db.q("SELECT filial_id FROM hosts WHERE id=?", (hid,))
                    if not h:
                        return self._json({"erro": "dispositivo nao encontrado"}, 404)
                    d = validar_dispositivo(dados, parcial=True)
                    if d:
                        try:
                            gravar_dispositivo(app.db, h[0]["filial_id"], d, hid)
                        except sqlite3.IntegrityError:
                            return self._json({"erro": f"{d.get('endereco')} ja esta cadastrado."}, 409)
                    return self._json({"ok": True})
                if len(p) == 4 and p[:2] == ["api", "dispositivos"] and p[3] == "pausar":
                    hid = self._id(p[2])
                    h = app.db.q("SELECT * FROM hosts WHERE id=?", (hid,))
                    if not h:
                        return self._json({"erro": "dispositivo nao encontrado"}, 404)
                    novo = 0 if h[0]["ativo"] else 1
                    app.db.x("UPDATE hosts SET ativo=?, status='NOVO', falhas=0, primeira_falha=NULL WHERE id=?",
                             (novo, hid))
                    log.info("%s: %s", "Reativado" if novo else "Pausado", h[0]["endereco"])
                    if novo:
                        app.monitor.acordar.set()
                    return self._json({"ok": True})
            except ValueError as ex:
                return self._json({"erro": str(ex)}, 400)
            if p == ["api", "encerrar"]:
                self._json({"ok": True})
                log.info("Encerrado pelo painel")
                threading.Thread(target=app.servidor.shutdown, daemon=True).start()
                return
            self._json({"erro": "nao encontrado"}, 404)

        def do_DELETE(self):
            if not self._autorizado():
                return
            p = [x for x in urlparse(self.path).path.split("/") if x]
            if len(p) == 3 and p[:2] in (["api", "dispositivos"], ["api", "filiais"]) and p[2].isdigit():
                i = int(p[2])
                if p[1] == "filiais":
                    hids = [r["id"] for r in app.db.q("SELECT id FROM hosts WHERE filial_id=?", (i,))]
                    nome = app.db.q("SELECT nome FROM filiais WHERE id=?", (i,))
                    app.db.x("DELETE FROM filiais WHERE id=?", (i,))
                    log.info("Filial removida: %s (%d dispositivos)", nome[0]["nome"] if nome else i, len(hids))
                else:
                    hids = [i]
                for hid in hids:
                    for t in ("pings", "eventos", "diario"):
                        app.db.x(f"DELETE FROM {t} WHERE host_id=?", (hid,))
                    app.db.x("DELETE FROM hosts WHERE id=?", (hid,))
                return self._json({"ok": True})
            self._json({"erro": "nao encontrado"}, 404)

    return H


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=f"Monitor de Filiais v{VERSAO}")
    ap.add_argument("--pasta", help="pasta do config.ini, banco e log (padrao: a pasta do programa)")
    ap.add_argument("--sem-navegador", action="store_true", help="nao abre o painel no navegador")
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
        print(json.dumps(dict(porta=cfg.web_porta, endereco=cfg.web_endereco,
                              link=f"http://{socket.gethostname()}:{cfg.web_porta}",
                              senha=bool(cfg.web_usuario or cfg.web_senha))))
        return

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
    log.info("Monitor de Filiais v%s iniciado. Painel: http://%s:%s (pasta %s)", VERSAO, socket.gethostname(),
             cfg.web_porta, pasta)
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
